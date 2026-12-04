// SPDX-License-Identifier: GPL-2.0
/* Owns AXI DMA S2MM's noncyclic SG ring. The tail is advanced only after a
 * completed buffer has been copied to userspace. No descriptor or payload is
 * modified while owned by DMA; source faults or exhaustion invalidate epoch.
 * Generic xilinx_dma must NOT bind to this engine. */
#include <linux/module.h>
#include <linux/compat.h>
#include <linux/platform_device.h>
#include <linux/of.h>
#include <linux/dma-mapping.h>
#include <linux/miscdevice.h>
#include <linux/fs.h>
#include <linux/poll.h>
#include <linux/uaccess.h>
#include <linux/slab.h>
#include <linux/workqueue.h>
#include <linux/iopoll.h>
#include <linux/interrupt.h>
#include <linux/clk.h>
#include "coherent_rx.h"

#define CRX_RING_COUNT 256
#define CRX_WATCHDOG_MS 5
#define CRX_PROGRESS_TIMEOUT_MS 1000
#define DMA_CR 0x30
#define DMA_SR 0x34
#define DMA_CURDESC 0x38
#define DMA_TAILDESC 0x40
#define DMA_RUN BIT(0)
#define DMA_RESET BIT(2)
#define DMA_IRQ_IOC BIT(12)
#define DMA_IRQ_ERR BIT(14)
#define DMA_IRQ_MASK GENMASK(14, 12)
#define DMA_ERRORS 0x770U
#define BD_COMPLETE BIT(31)
#define BD_ERRORS GENMASK(30, 28)
#define BD_SOF BIT(27)
#define BD_EOF BIT(26)
#define BD_LENGTH GENMASK(25, 0)
struct crx_bd {
    __le32 next_lo, next_hi, buffer_lo, buffer_hi;
    __le32 reserved[2], control, status, app[5], padding[3];
} __aligned(64);
struct crx_buffer { void *cpu; dma_addr_t dma; bool ready; };
struct crx_device {
    struct device *dev;
    void __iomem *regs, *dma_regs;
    struct clk_bulk_data clocks[2];
    struct miscdevice misc;
    struct mutex lock;
    spinlock_t irq_lock;
    wait_queue_head_t wait;
    struct delayed_work watchdog;
    struct crx_buffer buffers[CRX_RING_COUNT];
    struct crx_bd *bd;
    dma_addr_t bd_dma;
    unsigned int ready, queued, next_read, next_complete;
    u32 driver_fault, mode;
    u64 completed, consumed;
    unsigned long last_progress;
    bool opened, active, stopping, drained, removing;
};
static u64 crx_read64(struct crx_device *d, u32 offset)
{
    /* Hardware latches high on low read. Caller serializes via d->lock. */
    u32 lo = readl(d->regs + offset);
    return lo | ((u64)readl(d->regs + offset + 4) << 32);
}
static void crx_dma_address(struct crx_device *d, u32 offset, dma_addr_t address)
{
    /* Writing low TAILDESC starts/extends the transfer, so publish high first. */
    writel(upper_32_bits(address), d->dma_regs + offset + 4);
    writel(lower_32_bits(address), d->dma_regs + offset);
}
/* Avoid redundant STOP writes on the original v1 image, which returned SLVERR
 * while idle/faulted. Updated RTL accepts STOP in every state, closing the
 * remaining hardware-fault race between this read and the command write. */
static void crx_request_stop(struct crx_device *d)
{
    if (readl(d->regs + CRX_REG_STATUS) & CRX_STATUS_RUNNING)
        writel(d->mode | CRX_CTRL_STOP, d->regs + CRX_REG_CONTROL);
}
static void crx_fault(struct crx_device *d, u32 fault)
{
    unsigned long flags;
    spin_lock_irqsave(&d->irq_lock, flags);
    d->driver_fault |= fault;
    spin_unlock_irqrestore(&d->irq_lock, flags);
    crx_request_stop(d);
    wake_up_interruptible(&d->wait);
}
/* irq_lock held. AXI DMA descriptor COMPLETE publishes completed memory writes.
 * Scan in ring order; each descriptor holds exactly one framed AXIS packet. */
static void crx_collect(struct crx_device *d)
{
    while (d->active && d->queued && !d->driver_fault) {
        unsigned int index = d->next_complete;
        u32 status = le32_to_cpu(READ_ONCE(d->bd[index].status));
        if (!(status & BD_COMPLETE)) break;
        dma_rmb();
        if (d->buffers[index].ready || (status & BD_ERRORS) ||
            (status & BD_LENGTH) != CRX_FRAME_BYTES ||
            (status & (BD_SOF | BD_EOF)) != (BD_SOF | BD_EOF)) {
            d->driver_fault |= CRX_DRIVER_DMA;
            break;
        }
        d->buffers[index].ready = true;
        d->ready++;
        d->queued--;
        d->completed++;
        d->last_progress = jiffies;
        d->next_complete = (index + 1) % CRX_RING_COUNT;
    }
    if (d->active && !d->queued && !d->stopping)
        d->driver_fault |= CRX_DRIVER_STARVED;
}
static irqreturn_t crx_irq(int irq, void *arg)
{
    struct crx_device *d = arg;
    u32 status = readl(d->dma_regs + DMA_SR);
    unsigned long flags;
    if (!(status & DMA_IRQ_MASK)) return IRQ_NONE;
    writel(status & DMA_IRQ_MASK, d->dma_regs + DMA_SR);
    spin_lock_irqsave(&d->irq_lock, flags);
    if (d->active && (status & DMA_ERRORS)) d->driver_fault |= CRX_DRIVER_DMA;
    crx_collect(d);
    spin_unlock_irqrestore(&d->irq_lock, flags);
    if (READ_ONCE(d->driver_fault))
        crx_request_stop(d);
    wake_up_interruptible(&d->wait);
    return IRQ_HANDLED;
}
static int crx_stop_dma(struct crx_device *d)
{
    unsigned long flags;
    u32 cr;
    spin_lock_irqsave(&d->irq_lock, flags);
    d->active = false;
    spin_unlock_irqrestore(&d->irq_lock, flags);
    /* Reset cancels any partial transfer; this is only used after graceful
     * drain or invalidation, never between complete buffers. */
    writel(DMA_RESET, d->dma_regs + DMA_CR);
    return readl_poll_timeout(d->dma_regs + DMA_CR, cr, !(cr & DMA_RESET), 10, 100000);
}
static void crx_watchdog(struct work_struct *work)
{
    struct crx_device *d = container_of(to_delayed_work(work), struct crx_device, watchdog);
    u32 hw, fault;
    u64 emitted, completed;
    unsigned long flags;
    mutex_lock(&d->lock);
    if (!d->active) goto out;
    hw = readl(d->regs + CRX_REG_STATUS);
    fault = readl(d->regs + CRX_REG_FAULT);
    if (fault || (hw & (CRX_STATUS_OVERFLOW | CRX_STATUS_ALIGNMENT)))
        crx_fault(d, CRX_DRIVER_HARDWARE);
    spin_lock_irqsave(&d->irq_lock, flags);
    if (readl(d->dma_regs + DMA_SR) & DMA_ERRORS) d->driver_fault |= CRX_DRIVER_DMA;
    crx_collect(d);
    completed = d->completed;
    spin_unlock_irqrestore(&d->irq_lock, flags);
    if (!d->driver_fault && d->stopping && (hw & CRX_STATUS_STOPPED)) {
        emitted = crx_read64(d, CRX_REG_FRAMES);
        if (completed == emitted) {
            if (crx_stop_dma(d)) crx_fault(d, CRX_DRIVER_DMA);
            else d->drained = true;
            wake_up_interruptible(&d->wait);
            goto out;
        }
        if (completed > emitted) crx_fault(d, CRX_DRIVER_DMA);
    }
    if (!d->driver_fault && time_after(jiffies, READ_ONCE(d->last_progress) +
                                     msecs_to_jiffies(CRX_PROGRESS_TIMEOUT_MS)))
        crx_fault(d, CRX_DRIVER_TIMEOUT);
    if (d->driver_fault) {
        crx_request_stop(d);
        crx_stop_dma(d);
        wake_up_interruptible(&d->wait);
    } else {
        schedule_delayed_work(&d->watchdog, msecs_to_jiffies(CRX_WATCHDOG_MS));
    }
out:
    mutex_unlock(&d->lock);
}
static int crx_open(struct inode *inode, struct file *file)
{
    struct miscdevice *misc = file->private_data;
    struct crx_device *d = container_of(misc, struct crx_device, misc);
    int ret = 0;
    mutex_lock(&d->lock);
    if (d->opened || d->removing) ret = -EBUSY;
    else { d->opened = true; file->private_data = d; }
    mutex_unlock(&d->lock);
    return ret;
}
static int crx_release(struct inode *inode, struct file *file)
{
    struct crx_device *d = file->private_data;
    cancel_delayed_work_sync(&d->watchdog);
    mutex_lock(&d->lock);
    if (d->active) {
        crx_request_stop(d);
        crx_stop_dma(d);
    }
    d->opened = false;
    mutex_unlock(&d->lock);
    wake_up(&d->wait);
    return 0;
}
static int crx_start(struct crx_device *d, u32 mode)
{
    unsigned long flags;
    int i, ret;
    if (mode & ~CRX_CTRL_TEST) return -EINVAL;
    if (d->active || !(readl(d->regs + CRX_REG_STATUS) & CRX_STATUS_STOPPED)) return -EBUSY;
    if (readl(d->regs + 0x28) != 3 || readl(d->regs + 0x2c) != CRX_FRAME_SAMPLES ||
        readl(d->regs + 0x20) != 5000000 || readl(d->regs + 0x24) != 1 ||
        (!(readl(d->regs + 0x30) & CRX_LOCAL_SYNC_VALID) && !(mode & CRX_CTRL_TEST))) return -EINVAL;
    ret = crx_stop_dma(d);
    if (ret) return ret;
    writel(mode | CRX_CTRL_CLEAR, d->regs + CRX_REG_CONTROL);
    if (readl(d->regs + CRX_REG_FAULT)) return -EIO;
    d->mode = mode;
    spin_lock_irqsave(&d->irq_lock, flags);
    d->completed = d->consumed = 0;
    d->queued = CRX_RING_COUNT;
    d->ready = d->next_read = d->next_complete = 0;
    d->driver_fault = 0;
    d->stopping = d->drained = false;
    for (i = 0; i < CRX_RING_COUNT; i++) {
        dma_addr_t next = d->bd_dma + ((i + 1) % CRX_RING_COUNT) * sizeof(*d->bd);
        struct crx_bd *bd = &d->bd[i];
        memset(bd, 0, sizeof(*bd));
        bd->next_lo = cpu_to_le32(lower_32_bits(next));
        bd->next_hi = cpu_to_le32(upper_32_bits(next));
        bd->buffer_lo = cpu_to_le32(lower_32_bits(d->buffers[i].dma));
        bd->buffer_hi = cpu_to_le32(upper_32_bits(d->buffers[i].dma));
        bd->control = cpu_to_le32(CRX_FRAME_BYTES);
        d->buffers[i].ready = false;
    }
    d->active = true;
    d->last_progress = jiffies;
    spin_unlock_irqrestore(&d->irq_lock, flags);
    dma_wmb();
    crx_dma_address(d, DMA_CURDESC, d->bd_dma);
    /* One completion IRQ per packet; noncyclic, no delay IRQ. */
    writel(DMA_RUN | DMA_IRQ_IOC | DMA_IRQ_ERR | BIT(16), d->dma_regs + DMA_CR);
    crx_dma_address(d, DMA_TAILDESC, d->bd_dma + (CRX_RING_COUNT - 1) * sizeof(*d->bd));
    wmb();
    writel(mode | CRX_CTRL_ARM, d->regs + CRX_REG_CONTROL);
    schedule_delayed_work(&d->watchdog, msecs_to_jiffies(CRX_WATCHDOG_MS));
    return 0;
}
static long crx_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
    struct crx_device *d = file->private_data;
    struct crx_status s = { .abi_version = 1 };
    unsigned long flags;
    u32 mode;
    int ret = 0;
    if (cmd == CRX_START && copy_from_user(&mode, (void __user *)arg, sizeof(mode))) return -EFAULT;
    mutex_lock(&d->lock);
    switch (cmd) {
    case CRX_START: ret = crx_start(d, mode); break;
    case CRX_STOP:
        if (d->active) {
            spin_lock_irqsave(&d->irq_lock, flags);
            d->stopping = true;
            spin_unlock_irqrestore(&d->irq_lock, flags);
            crx_request_stop(d);
        }
        break;
    case CRX_CANCEL:
        crx_fault(d, CRX_DRIVER_CANCELLED);
        ret = crx_stop_dma(d);
        break;
    case CRX_GET_STATUS:
        s.hardware_status = readl(d->regs + CRX_REG_STATUS);
        s.hardware_fault = readl(d->regs + CRX_REG_FAULT);
        spin_lock_irqsave(&d->irq_lock, flags);
        s.driver_fault = d->driver_fault;
        s.frames_completed = d->completed;
        s.frames_read = d->consumed;
        s.queued_buffers = d->queued;
        s.ready_buffers = d->ready;
        spin_unlock_irqrestore(&d->irq_lock, flags);
        s.frames_emitted = crx_read64(d, CRX_REG_FRAMES);
        s.node_id = readl(d->regs + 0x10);
        s.config_id = readl(d->regs + 0x14);
        s.epoch_id = crx_read64(d, 0x18);
        s.sample_rate_num = readl(d->regs + 0x20);
        s.sample_rate_den = readl(d->regs + 0x24);
        s.channel_mask = readl(d->regs + 0x28);
        s.samples_per_frame = readl(d->regs + 0x2c);
        s.flags = readl(d->regs + 0x30);
        if (copy_to_user((void __user *)arg, &s, sizeof(s))) ret = -EFAULT;
        break;
    default: ret = -ENOTTY;
    }
    mutex_unlock(&d->lock);
    return ret;
}
static ssize_t crx_read(struct file *file, char __user *buf, size_t count, loff_t *pos)
{
    struct crx_device *d = file->private_data;
    struct crx_buffer *b;
    unsigned long flags;
    unsigned int index;
    int ret;
    if (count != CRX_FRAME_BYTES) return -EINVAL;
    for (;;) {
        ret = mutex_lock_interruptible(&d->lock);
        if (ret) return ret;
        if (d->driver_fault || readl(d->regs + CRX_REG_FAULT)) { ret = -EIO; goto out; }
        index = d->next_read;
        b = &d->buffers[index];
        if (READ_ONCE(b->ready)) break;
        if (d->drained) { ret = 0; goto out; }
        if (!d->active) { ret = -ENODATA; goto out; }
        mutex_unlock(&d->lock);
        if (file->f_flags & O_NONBLOCK) return -EAGAIN;
        ret = wait_event_interruptible(d->wait, READ_ONCE(b->ready) ||
              READ_ONCE(d->driver_fault) || READ_ONCE(d->drained) || !READ_ONCE(d->active));
        if (ret) return ret;
    }
    dma_rmb();
    if (copy_to_user(buf, b->cpu, CRX_FRAME_BYTES)) { ret = -EFAULT; goto out; }
    spin_lock_irqsave(&d->irq_lock, flags);
    /* Recheck after copy: an IRQ can invalidate the epoch while copy faults. */
    if (d->driver_fault) { ret = -EIO; goto unlock; }
    b->ready = false;
    d->ready--;
    d->consumed++;
    d->next_read = (index + 1) % CRX_RING_COUNT;
    if (d->active && !d->stopping) {
        /* COMPLETE established ownership; only now clear it and publish tail.
         * DMA cannot revisit this descriptor until the tail is extended. */
        WRITE_ONCE(d->bd[index].status, cpu_to_le32(0));
        dma_wmb();
        d->queued++;
        crx_dma_address(d, DMA_TAILDESC, d->bd_dma + index * sizeof(*d->bd));
    }
    ret = CRX_FRAME_BYTES;
unlock:
    spin_unlock_irqrestore(&d->irq_lock, flags);
out:
    mutex_unlock(&d->lock);
    return ret;
}
static __poll_t crx_poll(struct file *file, poll_table *wait)
{
    struct crx_device *d = file->private_data;
    __poll_t mask = 0;
    poll_wait(file, &d->wait, wait);
    if (READ_ONCE(d->driver_fault)) mask |= EPOLLERR;
    if (READ_ONCE(d->buffers[d->next_read].ready)) mask |= EPOLLIN | EPOLLRDNORM;
    if (READ_ONCE(d->drained)) mask |= EPOLLHUP;
    return mask;
}
static const struct file_operations crx_fops = {
    .owner = THIS_MODULE, .open = crx_open, .release = crx_release,
    .read = crx_read, .unlocked_ioctl = crx_ioctl, .compat_ioctl = compat_ptr_ioctl,
    .poll = crx_poll, .llseek = no_llseek,
};
static int crx_probe(struct platform_device *pdev)
{
    struct crx_device *d;
    int ret, irq, i;
    BUILD_BUG_ON(sizeof(struct crx_bd) != 64);
    d = devm_kzalloc(&pdev->dev, sizeof(*d), GFP_KERNEL);
    if (!d) return -ENOMEM;
    d->dev = &pdev->dev;
    d->clocks[0].id = "axil";
    d->clocks[1].id = "fabric";
    ret = devm_clk_bulk_get(&pdev->dev, 2, d->clocks);
    if (ret) return ret;
    ret = clk_bulk_prepare_enable(2, d->clocks);
    if (ret) return ret;
    d->regs = devm_platform_ioremap_resource_byname(pdev, "csr");
    if (IS_ERR(d->regs)) { ret = PTR_ERR(d->regs); goto disable_clocks; }
    d->dma_regs = devm_platform_ioremap_resource_byname(pdev, "dma");
    if (IS_ERR(d->dma_regs)) { ret = PTR_ERR(d->dma_regs); goto disable_clocks; }
    if (readl(d->regs) != CRX_CSR_ID || readl(d->regs + 4) != 1) { ret = -ENODEV; goto disable_clocks; }
    ret = dma_set_mask_and_coherent(&pdev->dev, DMA_BIT_MASK(40));
    if (ret) goto disable_clocks;
    mutex_init(&d->lock);
    spin_lock_init(&d->irq_lock);
    init_waitqueue_head(&d->wait);
    INIT_DELAYED_WORK(&d->watchdog, crx_watchdog);
    ret = crx_stop_dma(d);
    if (ret) goto disable_clocks;
    d->bd = dma_alloc_coherent(d->dev, sizeof(*d->bd) * CRX_RING_COUNT, &d->bd_dma, GFP_KERNEL);
    if (!d->bd) { ret = -ENOMEM; goto disable_clocks; }
    for (i = 0; i < CRX_RING_COUNT; i++) {
        struct crx_buffer *b = &d->buffers[i];
        b->cpu = dma_alloc_coherent(d->dev, CRX_FRAME_BYTES, &b->dma, GFP_KERNEL);
        if (!b->cpu) { ret = -ENOMEM; goto free_buffers; }
    }
    irq = platform_get_irq(pdev, 0);
    if (irq < 0) { ret = irq; goto free_buffers; }
    ret = devm_request_irq(&pdev->dev, irq, crx_irq, 0, dev_name(&pdev->dev), d);
    if (ret) goto free_buffers;
    d->misc.minor = MISC_DYNAMIC_MINOR;
    d->misc.name = "coherent_rx";
    d->misc.fops = &crx_fops;
    d->misc.parent = &pdev->dev;
    d->misc.mode = 0600;
    platform_set_drvdata(pdev, d);
    ret = misc_register(&d->misc);
    if (!ret) return 0;
free_buffers:
    while (--i >= 0) dma_free_coherent(d->dev, CRX_FRAME_BYTES, d->buffers[i].cpu, d->buffers[i].dma);
    dma_free_coherent(d->dev, sizeof(*d->bd) * CRX_RING_COUNT, d->bd, d->bd_dma);
disable_clocks:
    clk_bulk_disable_unprepare(2, d->clocks);
    return ret;
}
static int crx_remove(struct platform_device *pdev)
{
    struct crx_device *d = platform_get_drvdata(pdev);
    int i;
    mutex_lock(&d->lock); d->removing = true; mutex_unlock(&d->lock);
    misc_deregister(&d->misc);
    wait_event(d->wait, !READ_ONCE(d->opened));
    cancel_delayed_work_sync(&d->watchdog);
    if (crx_stop_dma(d)) {
        /* Never free buffers which a nonresponsive DMA might still write. */
        dev_err(d->dev, "DMA failed to reset; coherent buffers intentionally retained\n");
    } else {
        for (i = 0; i < CRX_RING_COUNT; i++)
            dma_free_coherent(d->dev, CRX_FRAME_BYTES, d->buffers[i].cpu, d->buffers[i].dma);
        dma_free_coherent(d->dev, sizeof(*d->bd) * CRX_RING_COUNT, d->bd, d->bd_dma);
    }
    clk_bulk_disable_unprepare(2, d->clocks);
    return 0;
}
static const struct of_device_id crx_of_match[] = {
    { .compatible = "wcsng,coherent-rx-1" }, { }
};
MODULE_DEVICE_TABLE(of, crx_of_match);
static struct platform_driver crx_driver = {
    .probe = crx_probe, .remove = crx_remove,
    .driver = { .name = "coherent_rx", .of_match_table = crx_of_match },
};
module_platform_driver(crx_driver);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Continuous RFSoC coherent RX noncyclic AXI DMA SG capture");
