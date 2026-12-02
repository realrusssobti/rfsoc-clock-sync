/* SPDX-License-Identifier: MIT */
#ifndef COHERENT_RX_H
#define COHERENT_RX_H
#ifdef __KERNEL__
#include <linux/ioctl.h>
#include <linux/types.h>
#else
#include <stdint.h>
#include <sys/ioctl.h>
#include <stddef.h>
typedef uint32_t __u32;
typedef uint64_t __u64;
#endif
#define CRX_FRAME_SAMPLES 4096U
#define CRX_FRAME_BYTES (64U + CRX_FRAME_SAMPLES * 8U)
#define CRX_CSR_ID 0x43525831U
#define CRX_MAGIC 0x31585243U
#define CRX_LOCAL_SYNC_VALID 1U
#define CRX_EXTERNAL_EPOCH 2U
#define CRX_OVERFLOW 4U
#define CRX_LOCK_LOSS 8U
#define CRX_TEST_PATTERN 16U
#define CRX_END 64U
#define CRX_ABORT 128U
#define CRX_REG_CONTROL 0x08
#define CRX_REG_STATUS 0x0c
#define CRX_REG_FAULT 0x44
#define CRX_REG_FRAMES 0x48
#define CRX_CTRL_ARM 1U
#define CRX_CTRL_STOP 2U
#define CRX_CTRL_CLEAR 4U
#define CRX_CTRL_TEST 8U
#define CRX_STATUS_RUNNING 1U
#define CRX_STATUS_OVERFLOW 2U
#define CRX_STATUS_ALIGNMENT 4U
#define CRX_STATUS_STOPPED 8U
/* Driver fault bits, separate from stream flags and FPGA hardware faults. */
#define CRX_DRIVER_DMA 1U
#define CRX_DRIVER_STARVED 2U
#define CRX_DRIVER_HARDWARE 4U
#define CRX_DRIVER_TIMEOUT 8U
#define CRX_DRIVER_CANCELLED 16U
struct crx_status {
    __u32 abi_version;
    __u32 hardware_status;
    __u32 hardware_fault;
    __u32 driver_fault;
    __u64 frames_completed;
    __u64 frames_read;
    __u64 frames_emitted;
    __u32 queued_buffers;
    __u32 ready_buffers;
    __u32 node_id;
    __u32 config_id;
    __u64 epoch_id;
    __u32 sample_rate_num;
    __u32 sample_rate_den;
    __u32 channel_mask;
    __u32 samples_per_frame;
    __u32 flags;
    __u32 reserved;
};
/* START input is test-pattern mode only: 0 or CRX_CTRL_TEST. */
#define CRX_START _IOW('R', 0x01, __u32)
#define CRX_STOP _IO('R', 0x02)
#define CRX_GET_STATUS _IOR('R', 0x03, struct crx_status)
#define CRX_CANCEL _IO('R', 0x04)
#endif
