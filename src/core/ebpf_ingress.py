"""eBPF Ingress Token-Bucket Manager for BandwidthLimiter.

Attaches a BPF_CGROUP_INET_INGRESS token-bucket program to cgroup v2 paths
for direct, zero-IFB download rate policing according to Part 3 specification.
"""

import logging
import os
import ctypes

logger = logging.getLogger("bandwidth_limiter.ebpf_ingress")

BPF_C_SOURCE = """
#include <uapi/linux/bpf.h>
#include <linux/pkt_cls.h>

struct rate_limit {
    u64 rate_bytes_per_sec;
    u64 bucket_tokens;
    u64 last_refill_ns;
};

BPF_ARRAY(rate_map, struct rate_limit, 1);

int ingress_token_bucket(struct __sk_buff *skb) {
    u32 index = 0;
    struct rate_limit *limit = rate_map.lookup(&index);
    if (!limit || limit->rate_bytes_per_sec == 0) {
        return 1;
    }

    u64 now = bpf_ktime_get_ns();
    u64 max_tokens = limit->rate_bytes_per_sec / 20ULL;
    if (max_tokens < 16384ULL) {
        max_tokens = 16384ULL;
    }
    if (max_tokens > 65536ULL) {
        max_tokens = 65536ULL;
    }

    if (limit->last_refill_ns == 0) {
        limit->last_refill_ns = now;
        limit->bucket_tokens = max_tokens;
    }

    u64 elapsed_ns = now - limit->last_refill_ns;
    u64 new_tokens = (elapsed_ns * limit->rate_bytes_per_sec) / 1000000000ULL;
    if (new_tokens > 0) {
        limit->bucket_tokens += new_tokens;
        if (limit->bucket_tokens > max_tokens) {
            limit->bucket_tokens = max_tokens;
        }
        u64 used_ns = (new_tokens * 1000000000ULL) / limit->rate_bytes_per_sec;
        limit->last_refill_ns += used_ns;
    }

    u64 pkt_len = skb->len;
    if (limit->bucket_tokens >= pkt_len) {
        limit->bucket_tokens -= pkt_len;
        return 1;
    } else {
        return 0;
    }
}
"""

class RateLimitStruct(ctypes.Structure):
    _fields_ = [
        ("rate_bytes_per_sec", ctypes.c_uint64),
        ("bucket_tokens", ctypes.c_uint64),
        ("last_refill_ns", ctypes.c_uint64),
    ]

class EBPFIngressManager:
    def __init__(self):
        self.bcc_available = False
        self.attached_programs = {}  # cgroup_dir -> dict(...)
        self._init_bcc()

    def _init_bcc(self):
        try:
            from bcc import BPF, BPFAttachType
            self.BPF = BPF
            self.BPFAttachType = BPFAttachType
            self.bcc_available = True
            logger.info("BCC (BPF Compiler Collection) initialized successfully for BPF_CGROUP_INET_INGRESS.")
        except Exception as e:
            self.bcc_available = False
            logger.warning(f"BCC not available or failed to load: {e}")

    def attach_ingress_limit(self, cgroup_dir: str, dl_bytes_per_sec: int) -> bool:
        """Attach or update eBPF ingress token-bucket program on cgroup v2 directory."""
        if not os.path.exists(cgroup_dir):
            logger.error(f"Cgroup directory '{cgroup_dir}' does not exist.")
            return False

        if cgroup_dir in self.attached_programs:
            return self.update_ingress_limit(cgroup_dir, dl_bytes_per_sec)

        if not self.bcc_available:
            logger.warning("BCC not available; skipping eBPF ingress attach.")
            return False

        try:
            bpf = self.BPF(text=BPF_C_SOURCE)
            fn = bpf.load_func("ingress_token_bucket", self.BPF.CGROUP_SKB)
            
            cgroup_fd = os.open(cgroup_dir, os.O_RDONLY)
            bpf.attach_func(fn, cgroup_fd, self.BPFAttachType.CGROUP_INET_INGRESS)

            max_burst = max(min(dl_bytes_per_sec // 20, 65536), 16384)
            rate_map = bpf.get_table("rate_map")
            val = RateLimitStruct()
            val.rate_bytes_per_sec = ctypes.c_uint64(dl_bytes_per_sec)
            val.bucket_tokens = ctypes.c_uint64(max_burst)
            val.last_refill_ns = ctypes.c_uint64(0)
            rate_map[ctypes.c_uint32(0)] = val

            self.attached_programs[cgroup_dir] = {
                "bpf": bpf,
                "fn": fn,
                "cgroup_fd": cgroup_fd
            }
            logger.info(f"Attached eBPF ingress token-bucket limit to '{cgroup_dir}' ({dl_bytes_per_sec} B/s)")
            return True
        except Exception as e:
            logger.error(f"Failed to attach eBPF ingress limit to '{cgroup_dir}': {e}")
            return False

    def update_ingress_limit(self, cgroup_dir: str, dl_bytes_per_sec: int) -> bool:
        """Live in-place update of rate_bytes_per_sec in BPF map."""
        if cgroup_dir not in self.attached_programs:
            return self.attach_ingress_limit(cgroup_dir, dl_bytes_per_sec)

        try:
            prog_data = self.attached_programs[cgroup_dir]
            bpf = prog_data["bpf"]
            rate_map = bpf.get_table("rate_map")
            
            max_burst = max(min(dl_bytes_per_sec // 20, 65536), 16384)
            val = RateLimitStruct()
            val.rate_bytes_per_sec = ctypes.c_uint64(dl_bytes_per_sec)
            val.bucket_tokens = ctypes.c_uint64(max_burst)
            val.last_refill_ns = ctypes.c_uint64(0)
            rate_map[ctypes.c_uint32(0)] = val

            logger.info(f"Updated live eBPF ingress rate limit for '{cgroup_dir}' to {dl_bytes_per_sec} B/s")
            return True
        except Exception as e:
            logger.error(f"Failed to update eBPF rate map for '{cgroup_dir}': {e}")
            return False

    def detach_ingress_limit(self, cgroup_dir: str) -> bool:
        """Detach eBPF program from cgroup v2 path using bpftool or bcc."""
        if not os.path.exists(cgroup_dir):
            return False

        # System-level detach via bpftool (works across process boundaries)
        try:
            subprocess.run(["bpftool", "cgroup", "detach", cgroup_dir, "ingress"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except Exception:
            pass

        # In-process detach via BCC
        if cgroup_dir in self.attached_programs:
            try:
                prog_data = self.attached_programs.pop(cgroup_dir)
                bpf = prog_data["bpf"]
                fn = prog_data["fn"]
                cgroup_fd = prog_data["cgroup_fd"]

                try:
                    bpf.detach_func(fn, cgroup_fd, self.BPFAttachType.CGROUP_INET_INGRESS)
                except Exception:
                    pass

                try:
                    os.close(cgroup_fd)
                except Exception:
                    pass
            except Exception:
                pass

        logger.info(f"Detached eBPF ingress limit from '{cgroup_dir}'")
        return True

    def detach_all(self):
        """Detach all attached eBPF programs on shutdown."""
        for cgroup_dir in list(self.attached_programs.keys()):
            self.detach_ingress_limit(cgroup_dir)
