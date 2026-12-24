- **The node's eBPF source is now `EUPL-1.2 OR GPL-2.0-only`.**
  [`rclone_bypass.bpf.c`](cmd/vmafx-node/bpf/rclone_bypass.bpf.c) is loaded into
  the Linux kernel, so it carries the kernel's licence as a second choice. The
  rest of the node stays EUPL-1.2
  ([ADR-3662](docs/adr/3662-bpf-source-dual-licence.md)).
