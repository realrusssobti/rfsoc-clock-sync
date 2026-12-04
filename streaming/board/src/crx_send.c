/* SPDX-License-Identifier: MIT */
#define _POSIX_C_SOURCE 200809L
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <netdb.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#include "coherent_rx.h"

#define MAX_MANIFEST (1024U * 1024U)
struct config {
    uint32_t node, config, rate_num, rate_den, channels, samples;
    uint64_t epoch;
    unsigned int seen;
};
struct context { int device, socket, timeout_ms; bool mock, boundary; };
static volatile sig_atomic_t interrupted;
static void on_signal(int sig) { (void)sig; interrupted = 1; }
static int64_t milliseconds(void) {
    struct timespec t; clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
}
static uint32_t le32(const unsigned char *p) {
    return (uint32_t)p[0] | (uint32_t)p[1]<<8 | (uint32_t)p[2]<<16 | (uint32_t)p[3]<<24;
}
static uint64_t le64(const unsigned char *p) { return le32(p) | (uint64_t)le32(p+4)<<32; }
static void put32(unsigned char *p, uint32_t n) { for (int i=0;i<4;i++) p[i]=(unsigned char)(n>>(i*8)); }
static void put64(unsigned char *p, uint64_t n) { put32(p,(uint32_t)n); put32(p+4,(uint32_t)(n>>32)); }
static int number(const char *s, uint64_t *out) {
    char *end;
    if (!*s || *s=='-' || *s=='+') return -1;
    errno=0; unsigned long long n=strtoull(s,&end,10);
    if (errno || *end) return -1;
    *out=(uint64_t)n; return 0;
}
/* Strict bounded JSON scanner, with no floating point conversion of epoch IDs.
 * Unknown metadata is retained verbatim. Required numeric fields must be JSON
 * integers and required strings must match the v1 distributed capture contract. */
struct json { const char *p, *end; struct config *config; };
static void whitespace(struct json *j) { while (j->p<j->end && (*j->p==' ' || *j->p=='\n' || *j->p=='\t' || *j->p=='\r')) j->p++; }
static int string(struct json *j, char *out, size_t size) {
    size_t n=0;
    if (j->p==j->end || *j->p++!='"') return -1;
    while (j->p<j->end) {
        unsigned char c=(unsigned char)*j->p++;
        if (c=='"') { if (out) out[n<size?n:size-1]=0; return 0; }
        if (c<32) return -1;
        if (c=='\\') {
            if (j->p==j->end) return -1;
            c=(unsigned char)*j->p++;
            if (c=='u') {
                for (int i=0;i<4;i++) {
                    if (j->p==j->end || !*j->p || !strchr("0123456789abcdefABCDEF",*j->p++)) return -1;
                }
                c='?'; /* Escaped required keys deliberately cannot match. */
            } else if (!strchr("\"\\/bfnrt",c)) return -1;
        }
        if (out && n+1<size) out[n]=c;
        n++;
    }
    return -1;
}
static int value(struct json *j, int depth);
static int store_field(struct json *j, const char *key, const char *start, const char *end) {
    const char *names[]={"node_id","config_id","sample_rate_num","sample_rate_den","channel_mask","samples_per_frame","epoch_id","schema_version","sample_format","epoch_mode","distributed_coherence","clock_source"};
    int k=-1;
    for (int i=0;i<12;i++) if (!strcmp(key,names[i])) k=i;
    if (k<0) return 0;
    unsigned bit=1U<<k;
    if (j->config->seen & bit) return -1;
    j->config->seen |= bit;
    if (k>=8) {
        const char *expected[]={"\"ci16_le\"","\"independent\"","\"requires_pilot_calibration\"","\"esp32_disciplined_20mhz\""};
        return (size_t)(end-start)==strlen(expected[k-8]) && !memcmp(start,expected[k-8],(size_t)(end-start)) ? 0:-1;
    }
    char text[32]; uint64_t n;
    if (end-start<=0 || end-start>=(ptrdiff_t)sizeof(text)) return -1;
    memcpy(text,start,(size_t)(end-start)); text[end-start]=0;
    if (number(text,&n) || (k!=6 && n>UINT32_MAX)) return -1;
    switch(k) {
    case 0:j->config->node=(uint32_t)n;break;
    case 1:j->config->config=(uint32_t)n;break;
    case 2:j->config->rate_num=(uint32_t)n;break;
    case 3:j->config->rate_den=(uint32_t)n;break;
    case 4:j->config->channels=(uint32_t)n;break;
    case 5:j->config->samples=(uint32_t)n;break;
    case 6:j->config->epoch=n;break;
    case 7:if(n!=1)return -1;break;
    }
    return 0;
}
static int value(struct json *j, int depth) {
    if (depth>64) return -1;
    whitespace(j); if (j->p==j->end) return -1;
    char c=*j->p;
    if(c=='"') return string(j,NULL,0);
    if(c=='{' || c=='[') {
        char close=c=='{'?'}':']'; j->p++; whitespace(j);
        if(j->p<j->end && *j->p==close){j->p++;return 0;}
        for(;;) {
            char key[128]={0};
            if(c=='{') {
                if(string(j,key,sizeof(key)))return -1;
                whitespace(j); if(j->p==j->end || *j->p++!=':')return -1;
            }
            whitespace(j); const char *start=j->p;
            if(value(j,depth+1))return -1;
            const char *end=j->p;
            if(c=='{' && depth==0 && store_field(j,key,start,end))return -1;
            whitespace(j); if(j->p==j->end)return -1;
            if(*j->p==close){j->p++;return 0;}
            if(*j->p++!=',')return -1;
            whitespace(j);
        }
    }
    const char *literals[]={"true","false","null"};
    for(int i=0;i<3;i++) {
        size_t n=strlen(literals[i]);
        if((size_t)(j->end-j->p)>=n && !memcmp(j->p,literals[i],n)){j->p+=n;return 0;}
    }
    if(*j->p=='-')j->p++;
    if(j->p==j->end)return -1;
    if(*j->p=='0')j->p++;
    else {
        if(*j->p<'1'||*j->p>'9')return -1;
        while(j->p<j->end && *j->p>='0'&&*j->p<='9')j->p++;
    }
    if(j->p<j->end && *j->p=='.') {
        j->p++;const char *s=j->p;
        while(j->p<j->end&&*j->p>='0'&&*j->p<='9')j->p++;
        if(j->p==s)return -1;
    }
    if(j->p<j->end && (*j->p=='e'||*j->p=='E')) {
        j->p++;if(j->p<j->end&&(*j->p=='+'||*j->p=='-'))j->p++;
        const char *s=j->p;
        while(j->p<j->end&&*j->p>='0'&&*j->p<='9')j->p++;
        if(j->p==s)return -1;
    }
    return 0;
}
static char *read_manifest(const char *path, size_t *size, struct config *cfg, bool wire) {
    FILE *f=fopen(path,"rb"); if(!f)return NULL;
    char *data=malloc(MAX_MANIFEST+1); if(!data){fclose(f);return NULL;}
    *size=fread(data,1,MAX_MANIFEST+1,f);
    bool error=ferror(f); fclose(f);
    if(error || *size>MAX_MANIFEST || !*size){free(data);errno=EINVAL;return NULL;}
    struct json j={data,data+*size,cfg};
    whitespace(&j);
    if(j.p==j.end || *j.p!='{' || value(&j,0))goto invalid;
    whitespace(&j);
    if(j.p!=j.end || cfg->seen!=0xfff || cfg->rate_num!=5000000 || cfg->rate_den!=1 || (!wire && cfg->channels!=3) || (wire && cfg->channels!=1 && cfg->channels!=2) || cfg->samples!=4096)goto invalid;
    return data;
invalid: free(data);errno=EINVAL;return NULL;
}
static int hardware_check(struct context *ctx) {
    if(ctx->mock)return 0;
    struct crx_status s;
    if(ioctl(ctx->device,CRX_GET_STATUS,&s)<0)return -1;
    if(s.driver_fault || s.hardware_fault) {
        fprintf(stderr,"capture fault: driver=0x%x hardware=0x%x\n",s.driver_fault,s.hardware_fault);
        errno=EIO;return -1;
    }
    return 0;
}
static int send_bytes(struct context *ctx,const void *data,size_t length,bool check) {
    size_t done=0; int64_t deadline=milliseconds()+ctx->timeout_ms;
    while(done<length) {
        if(milliseconds()>=deadline){errno=ETIMEDOUT;goto fail;}
        if(check && (interrupted || hardware_check(ctx))) { errno=ECANCELED;goto fail; }
        ssize_t n=send(ctx->socket,(const char *)data+done,length-done,0);
        if(n>0){done+=(size_t)n;continue;}
        if(n<0 && errno!=EINTR && errno!=EAGAIN && errno!=EWOULDBLOCK)goto fail;
        int64_t remain=deadline-milliseconds();
        if(remain<=0){errno=ETIMEDOUT;goto fail;}
        struct pollfd p={ctx->socket,POLLOUT,0};
        int rc=poll(&p,1,remain<100?(int)remain:100);
        if(rc<0&&errno!=EINTR)goto fail;
        if(rc>0&&(p.revents&(POLLERR|POLLHUP|POLLNVAL))){errno=EPIPE;goto fail;}
    }
    ctx->boundary=true;return 0;
fail: if(done)ctx->boundary=false;return -1;
}
static int connect_host(const char *endpoint,int timeout_ms) {
    char *copy=strdup(endpoint);if(!copy)return -1;
    char *host=copy,*port=NULL;
    if(*host=='['){host++;char *end=strchr(host,']');if(end&&end[1]==':'){*end=0;port=end+2;}}
    else {port=strrchr(copy,':');if(port)*port++=0;}
    if(!port||!*port||!*host){free(copy);errno=EINVAL;return -1;}
    struct addrinfo hints={0},*list=NULL;hints.ai_socktype=SOCK_STREAM;hints.ai_family=AF_UNSPEC;
    if(getaddrinfo(host,port,&hints,&list)){free(copy);errno=EINVAL;return -1;}
    int fd=-1;
    for(struct addrinfo *a=list;a;a=a->ai_next) {
        fd=socket(a->ai_family,a->ai_socktype,a->ai_protocol);if(fd<0)continue;
        if(fcntl(fd,F_SETFL,O_NONBLOCK)<0){close(fd);fd=-1;continue;}
        int rc=connect(fd,a->ai_addr,a->ai_addrlen);
        if(rc<0&&errno==EINPROGRESS) {
            struct pollfd p={fd,POLLOUT,0};rc=poll(&p,1,timeout_ms);
            int error=ETIMEDOUT;socklen_t n=sizeof(error);
            if(rc>0&&getsockopt(fd,SOL_SOCKET,SO_ERROR,&error,&n)==0&&!error)rc=0;
            else{errno=error;rc=-1;}
        }
        if(rc==0)break;
        close(fd);fd=-1;
    }
    freeaddrinfo(list);free(copy);return fd;
}
static int validate_header(const unsigned char *p,const struct config *c,uint64_t seq,uint64_t sample,uint32_t *flags) {
    *flags=le32(p+12);
    if(le32(p)!=CRX_MAGIC || p[4]!=1 || p[5]!=0 || p[6]!=64 || p[7]!=0 ||
       le32(p+8)!=c->node || le64(p+16)!=c->epoch || le64(p+24)!=seq || le64(p+32)!=sample ||
       le32(p+40)!=c->samples || le32(p+44)!=c->channels || le32(p+48)!=c->rate_num ||
       le32(p+52)!=c->rate_den || le32(p+56)!=CRX_FRAME_BYTES-64 || le32(p+60)!=c->config ||
       (*flags & ~(CRX_LOCAL_SYNC_VALID|CRX_TEST_PATTERN)) ||
       !(*flags & (CRX_LOCAL_SYNC_VALID|CRX_TEST_PATTERN))) {
        errno=EBADMSG;return -1;
    }
    return 0;
}
static void end_header(unsigned char *p,const struct config *c,uint64_t seq,uint64_t sample,uint32_t flags) {
    memset(p,0,64);put32(p,CRX_MAGIC);p[4]=1;p[6]=64;
    put32(p+8,c->node);put32(p+12,flags|CRX_END);put64(p+16,c->epoch);
    put64(p+24,seq);put64(p+32,sample);put32(p+44,c->channels);put32(p+48,c->rate_num);
    put32(p+52,c->rate_den);put32(p+60,c->config);
}
static int next_frame(struct context *ctx,unsigned char *buffer) {
    if(ctx->mock) {
        size_t got=0;
        while(got<CRX_FRAME_BYTES) {
            ssize_t n=read(ctx->device,buffer+got,CRX_FRAME_BYTES-got);
            if(n>0){got+=(size_t)n;continue;}
            if(n<0&&errno==EINTR)continue;
            if(n==0&&!got)return 0;
            errno=EBADMSG;return -1;
        }
        return 1;
    }
    int64_t deadline=milliseconds()+ctx->timeout_ms+2000;
    for(;;) {
        if(interrupted || hardware_check(ctx)){errno=ECANCELED;return -1;}
        ssize_t n=read(ctx->device,buffer,CRX_FRAME_BYTES);
        if(n==CRX_FRAME_BYTES)return 1;
        if(n==0)return 0;
        if(n>0){errno=EBADMSG;return -1;}
        if(errno!=EINTR&&errno!=EAGAIN)return -1;
        if(milliseconds()>=deadline){errno=ETIMEDOUT;return -1;}
        struct pollfd p={ctx->device,POLLIN,0};
        int rc=poll(&p,1,100);
        if(rc<0&&errno!=EINTR)return -1;
    }
}
static void usage(const char *exe) {
    fprintf(stderr,"Usage: %s --manifest FILE --connect HOST:PORT [--device /dev/coherent_rx] [--frames N] [--timeout-ms 1000] [--test-pattern] [--wire-manifest FILE]\n       %s --manifest FILE --connect HOST:PORT --mock RAW_FRAMES --frames N\n",exe,exe);
}
/* Acquisition is already stopped/drained here. Ask the clock supervisor to
 * sample sticky lock status one final time before publishing a successful END.
 * A missing/dead/rejecting supervisor can never certify RF acquisition. */
static int final_health(int fd, int timeout_ms) {
    unsigned char request='?', answer=0;
    if(send(fd,&request,1,0)!=1)return -1;
    int64_t deadline=milliseconds()+timeout_ms;
    while(!interrupted && milliseconds()<deadline) {
        struct pollfd p={fd,POLLIN,0};
        int rc=poll(&p,1,100);
        if(rc<0&&errno!=EINTR)return -1;
        if(rc>0) return recv(fd,&answer,1,0)==1 && answer=='1' ? 0:-1;
    }
    errno=ETIMEDOUT;return -1;
}
int main(int argc,char **argv) {
    const char *manifest_path=NULL,*wire_manifest_path=NULL,*endpoint=NULL,*device_path="/dev/coherent_rx";
    uint64_t limit=0;uint32_t mode=0;int health_fd=-1;
    struct context ctx={-1,-1,1000,false,true};
    for(int i=1;i<argc;i++) {
        if(!strcmp(argv[i],"--test-pattern")){mode=CRX_CTRL_TEST;continue;}
        if(i+1>=argc){usage(argv[0]);return 2;}
        const char *option=argv[i],*arg=argv[++i];
        if(!strcmp(option,"--manifest"))manifest_path=arg;
        else if(!strcmp(option,"--wire-manifest"))wire_manifest_path=arg;
        else if(!strcmp(option,"--connect"))endpoint=arg;
        else if(!strcmp(option,"--device"))device_path=arg;
        else if(!strcmp(option,"--mock")){device_path=arg;ctx.mock=true;}
        else if(!strcmp(option,"--frames")){if(number(arg,&limit)||!limit){usage(argv[0]);return 2;}}
        else if(!strcmp(option,"--timeout-ms")){uint64_t t;if(number(arg,&t)||t<10||t>60000){usage(argv[0]);return 2;}ctx.timeout_ms=(int)t;}
        else if(!strcmp(option,"--health-fd")){uint64_t n;if(number(arg,&n)||n>INT_MAX){usage(argv[0]);return 2;}health_fd=(int)n;}
        else{usage(argv[0]);return 2;}
    }
    if(!manifest_path||!endpoint||(ctx.mock&&!limit)){usage(argv[0]);return 2;}
    if(!ctx.mock && !(mode&CRX_CTRL_TEST) && health_fd<0) {
        fprintf(stderr,"RF acquisition requires control.py and its --health-fd supervisor\n");return 2;
    }
    signal(SIGPIPE,SIG_IGN);signal(SIGINT,on_signal);signal(SIGTERM,on_signal);
    struct config cfg={0};size_t manifest_size;
    char *manifest=read_manifest(manifest_path,&manifest_size,&cfg,false);
    if(!manifest){perror("manifest");return 1;}
    struct config wire_cfg=cfg;
    if(wire_manifest_path) {
        struct config selected={0};size_t wire_size;
        char *wire_manifest=read_manifest(wire_manifest_path,&wire_size,&selected,true);
        if(!wire_manifest || selected.node!=cfg.node || selected.config!=cfg.config ||
           selected.epoch!=cfg.epoch || selected.rate_num!=cfg.rate_num ||
           selected.rate_den!=cfg.rate_den || selected.samples!=cfg.samples) {
            fprintf(stderr,"wire manifest must select one source channel without changing capture identity\n");
            free(wire_manifest);free(manifest);return 1;
        }
        free(manifest);manifest=wire_manifest;manifest_size=wire_size;wire_cfg=selected;
    }
    ctx.device=open(device_path,O_RDONLY|O_NONBLOCK);
    if(ctx.device<0){perror("capture device");free(manifest);return 1;}
    struct crx_status status;
    if(!ctx.mock && (ioctl(ctx.device,CRX_GET_STATUS,&status)<0 || status.abi_version!=1 ||
        status.node_id!=cfg.node || status.config_id!=cfg.config || status.epoch_id!=cfg.epoch ||
        status.sample_rate_num!=cfg.rate_num || status.sample_rate_den!=cfg.rate_den ||
        status.channel_mask!=cfg.channels || status.samples_per_frame!=cfg.samples ||
        !(status.hardware_status&CRX_STATUS_STOPPED) || status.hardware_fault ||
        (!(status.flags&CRX_LOCAL_SYNC_VALID)&&!(mode&CRX_CTRL_TEST)))) {
        fprintf(stderr,"device/manifest mismatch or device not ready; not armed\n");close(ctx.device);free(manifest);return 1;
    }
    ctx.socket=connect_host(endpoint,ctx.timeout_ms);
    if(ctx.socket<0){perror("connect");close(ctx.device);free(manifest);return 1;}
    unsigned char prefix[8]={'C','R','X','M'};put32(prefix+4,(uint32_t)manifest_size);
    if(send_bytes(&ctx,prefix,8,false)||send_bytes(&ctx,manifest,manifest_size,false)) {
        perror("manifest transmission");close(ctx.socket);close(ctx.device);free(manifest);return 1;
    }
    free(manifest);
    bool started=false,stopping=false,failed=false;
    uint64_t sequence=0,sample=0;uint32_t stream_flags=0;
    unsigned char *buffer=malloc(CRX_FRAME_BYTES);
    if(!buffer){failed=true;goto finish;}
    if(!ctx.mock&&ioctl(ctx.device,CRX_START,&mode)<0){perror("ARM");failed=true;goto finish;}
    started=true;
    for(;;) {
        if(interrupted){failed=true;break;}
        int rc=next_frame(&ctx,buffer);
        if(rc<0){perror("capture");failed=true;break;}
        if(rc==0){
            if(!stopping){fprintf(stderr,"unexpected capture EOF\n");failed=true;}
            break;
        }
        uint32_t flags;
        if(validate_header(buffer,&cfg,sequence,sample,&flags)||
            (sequence&&flags!=stream_flags) ||
            (!!(flags&CRX_TEST_PATTERN)!=!!(mode&CRX_CTRL_TEST))) {
            fprintf(stderr,"invalid/discontinuous DMA frame at sequence %"PRIu64"\n",sequence);failed=true;break;
        }
        stream_flags=flags;
        size_t wire_bytes=CRX_FRAME_BYTES;
        if(wire_cfg.channels!=cfg.channels) {
            /* Validate the complete original DMA frame first. Compact only the
             * selected I/Q lane; no decimation or sample-index change occurs. */
            unsigned channel=wire_cfg.channels==2 ? 1U:0U;
            for(unsigned i=0;i<cfg.samples;i++)
                memmove(buffer+64+i*4,buffer+64+i*8+channel*4,4);
            put32(buffer+44,wire_cfg.channels);
            put32(buffer+56,cfg.samples*4);
            wire_bytes=64+cfg.samples*4;
        }
        if(send_bytes(&ctx,buffer,wire_bytes,true)){perror("stream transmission");failed=true;break;}
        sequence++;sample+=cfg.samples;
        if(limit&&sequence>=limit&&!stopping) {
            stopping=true;
            if(ctx.mock)break;
            if(ioctl(ctx.device,CRX_STOP)<0){perror("STOP");failed=true;break;}
        }
    }
finish:
    if(interrupted)failed=true;
    if(started&&!ctx.mock&&!failed&&hardware_check(&ctx))failed=true;
    if(started&&!failed&&health_fd>=0&&final_health(health_fd,ctx.timeout_ms)) {
        fprintf(stderr,"final clock-health check failed\n");failed=true;
    }
    if(started&&!ctx.mock&&failed)ioctl(ctx.device,CRX_CANCEL);
    if(ctx.boundary) {
        unsigned char terminal[64];
        end_header(terminal,&wire_cfg,sequence,sample,stream_flags|(failed?CRX_ABORT:0));
        if(send_bytes(&ctx,terminal,sizeof(terminal),false))failed=true;
    }
    fprintf(stderr,"%s: %"PRIu64" frames, %"PRIu64" samples/channel\n",failed?"ABORT":"complete",sequence,sample);
    free(buffer);close(ctx.socket);close(ctx.device);
    return failed?1:0;
}
