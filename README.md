# Docksmith

A simplified Docker-like container build and runtime system built from scratch in Python. Docksmith implements content-addressed image layers, a deterministic build cache with cascade invalidation, and real Linux process isolation using kernel namespaces and `chroot` — with no dependency on Docker, runc, or any existing container runtime.

---

## Table of Contents

- [Overview](#overview)
- [Architecture](#architecture)
- [Directory Structure](#directory-structure)
- [Requirements](#requirements)
- [Setup](#setup)
- [The Docksmithfile](#the-docksmithfile)
- [CLI Reference](#cli-reference)
- [Build Cache](#build-cache)
- [Image Format](#image-format)
- [Container Runtime & Isolation](#container-runtime--isolation)
- [Sample App Demo](#sample-app-demo)
- [Design Decisions](#design-decisions)

---

## Overview

Docksmith is a single-file CLI tool (`docksmith.py`) with no daemon. It reads a `Docksmithfile`, executes build instructions in an isolated environment, stores immutable content-addressed layer tars on disk, and runs containers using Linux namespaces and `chroot`.

**What it implements:**
- A build system for 6 instructions: `FROM`, `COPY`, `RUN`, `WORKDIR`, `ENV`, `CMD`
- A deterministic, correct build cache with cascade invalidation
- A container runtime using `unshare(CLONE_NEWNS | CLONE_NEWPID | CLONE_NEWUTS)` + `chroot`
- A local image store under `~/.docksmith/`

**What is explicitly out of scope:**
- Networking, image registries, resource limits, multi-stage builds, bind mounts, detached containers, daemon processes

---

## Architecture

```
docksmith.py  (single CLI binary, no daemon)
│
├── Parser          — reads Docksmithfile, validates instructions
├── Build Engine    — executes instructions, manages layers and cache
├── Layer Store     — content-addressed tar files in ~/.docksmith/layers/
├── Image Store     — JSON manifests in ~/.docksmith/images/
├── Cache Index     — key→layer mappings in ~/.docksmith/cache/
└── Runtime         — assembles rootfs, isolates process, execs command
```

All state lives on disk under `~/.docksmith/`:

```
~/.docksmith/
├── images/       # one JSON manifest per image  (e.g. myapp:latest.json)
├── layers/       # content-addressed tar files  (e.g. sha256abc123....tar)
└── cache/        # cache key → layer digest mappings
```

---

## Directory Structure

```
docksmith/
├── docksmith.py       # the entire implementation
├── Docksmithfile      # build instructions for the sample app
├── app.sh             # sample application
└── base_fs/           # minimal root filesystem used as base image
    ├── bin/
    │   └── sh
    ├── lib/
    └── lib64/
```

---

## Requirements

- **Linux** (or WSL2 on Windows)
- Python 3.8+
- `sudo` / root privileges (required for `chroot` and `unshare`)
- No third-party Python packages needed — standard library only

> **WSL note:** Run all commands with `sudo`. The `chroot` system call requires `CAP_SYS_CHROOT`, which needs root.

---

## Setup

**1. Clone the repo**

```bash
git clone https://github.com/yourusername/docksmith.git
cd docksmith
```

**2. Package the base filesystem into a tar**

```bash
tar -cf base_fs.tar -C base_fs .
```

**3. Import it into the local store**

```bash
sudo python3 docksmith.py import base_fs.tar alpine:latest
```

This registers `alpine:latest` in `~/.docksmith/images/` and copies the layer tar into `~/.docksmith/layers/`. All subsequent builds and runs work fully offline — nothing is ever downloaded.

---

## The Docksmithfile

The `Docksmithfile` is Docksmith's equivalent of a Dockerfile. Every build reads one from the context directory. All six instructions are required and supported:

```dockerfile
FROM alpine:latest

WORKDIR /app

ENV APP_ENV=production

COPY app.sh .

RUN /bin/sh -c "echo build complete"

CMD ["/bin/sh", "/app/app.sh"]
```

### Instruction reference

| Instruction | Produces a layer | Description |
|---|---|---|
| `FROM <name:tag>` | No | Load base image from local store. Fails with a clear error if not found. |
| `WORKDIR <path>` | No | Set working directory for subsequent instructions. Creates the directory if it doesn't exist. |
| `ENV <KEY>=<VALUE>` | No | Store an environment variable in the image config. Injected into every `RUN` and container. |
| `COPY <src> <dest>` | Yes | Copy files from the build context into the image. Supports `*` and `**` globs. |
| `RUN <command>` | Yes | Execute a shell command inside the assembled image filesystem (isolated, not on the host). |
| `CMD ["exec","arg"]` | No | Default command when the container starts. Must be a JSON array. |

Only these 6 instructions are supported. Any unrecognised instruction fails immediately with the line number.

---

## CLI Reference

### `docksmith import`

Import a rootfs tarball as a base image into the local store. Run this once during setup before any build.

```bash
sudo python3 docksmith.py import <tarball.tar> <name:tag>
```

Example:
```bash
sudo python3 docksmith.py import base_fs.tar alpine:latest
```

---

### `docksmith build`

Parse the `Docksmithfile` in the context directory, execute all steps, write the image manifest.

```bash
sudo python3 docksmith.py build -t <name:tag> [--no-cache] <context_dir>
```

| Flag | Description |
|---|---|
| `-t <name:tag>` | Name and tag for the image |
| `--no-cache` | Skip all cache lookups for this build |
| `<context_dir>` | Directory containing the Docksmithfile and source files (default: `.`) |

Example:
```bash
sudo python3 docksmith.py build -t myapp:latest .
sudo python3 docksmith.py build --no-cache -t myapp:latest .
```

Output format:
```
Step 1/6 : FROM alpine:latest
  → Base 'alpine:latest' loaded (1 layers)
Step 2/6 : WORKDIR /app
  → WORKDIR: /app
Step 3/6 : ENV APP_ENV=production
  → ENV APP_ENV=production
Step 4/6 : COPY  [CACHE MISS]
  → Copied app.sh
  → Layer sha256:f016e59837a6  (10240 bytes)
     (0.04s)
Step 5/6 : RUN  [CACHE MISS]
  → RUN: /bin/sh -c "echo build complete"
build complete
  → Layer sha256:84ff92691f90  (10240 bytes)
     (0.06s)
Step 6/6 : CMD ['/bin/sh', '/app/app.sh']
  → CMD set

Successfully built sha256:dcd0bdde2a31  myapp:latest
Total time: 0.10s
```

---

### `docksmith run`

Assemble the image filesystem, start the container in the foreground, wait for exit.

```bash
sudo python3 docksmith.py run [-e KEY=VALUE] <name:tag> [cmd]
```

| Flag | Description |
|---|---|
| `-e KEY=VALUE` | Override or add an environment variable. Repeatable. |
| `[cmd]` | Override the image CMD. |

Examples:
```bash
sudo python3 docksmith.py run myapp:latest
sudo python3 docksmith.py run -e APP_ENV=development myapp:latest
sudo python3 docksmith.py run myapp:latest /bin/sh
```

---

### `docksmith images`

List all images in the local store.

```bash
sudo python3 docksmith.py images
```

Output:
```
NAME                     TAG              IMAGE ID         CREATED
----------------------------------------------------------------------------
alpine                   latest           9d42ac220bb5     2026-04-15T14:25:34+00:00
myapp                    latest           dcd0bdde2a31     2026-04-15T14:25:48+00:00
```

---

### `docksmith rmi`

Remove an image manifest and all its associated layer files from disk.

```bash
sudo python3 docksmith.py rmi <name:tag>
```

Example:
```bash
sudo python3 docksmith.py rmi myapp:latest
```

> Note: no reference counting is performed. If two images share a layer and one is deleted, the shared layer file is gone and the other image will be broken. This is expected behaviour per spec.

---

## Build Cache

The cache is deterministic and correct. Before every `COPY` or `RUN`, a cache key is computed as the SHA-256 of:

1. **Previous layer digest** — the digest of the last `COPY` or `RUN` layer (or the base image's manifest digest for the first layer-producing step). This ensures a `FROM` change invalidates all downstream steps.
2. **Instruction text** — the full instruction line as written in the Docksmithfile.
3. **Current WORKDIR** — the working directory at the time this instruction is reached.
4. **Current ENV state** — all accumulated `KEY=VALUE` pairs, serialised in lexicographically sorted key order.
5. **Source file hashes** (COPY only) — SHA-256 of each matched source file's raw bytes, in sorted path order.

### Cache behaviour

| Situation | Result |
|---|---|
| Key matches + layer file on disk | `[CACHE HIT]` — skip execution, reuse layer |
| Key missing or layer file gone | `[CACHE MISS]` — execute, store result |
| Any step is a miss | All subsequent steps cascade to misses |
| `--no-cache` passed | All steps are misses; layers still written normally |

### Invalidation triggers

| Trigger | Scope |
|---|---|
| A COPY source file changes | That step and all below |
| Instruction text changes | That step and all below |
| FROM image changes | All layer-producing steps |
| Layer file missing from disk | That step and all below |
| WORKDIR value changes | That step and all below |
| ENV value changes | That step and all below |
| `--no-cache` passed | All steps |

### Reproducible builds

Layer tars are always created with entries in **lexicographically sorted order** and all file timestamps **zeroed** (`mtime=0`, `uid=0`, `gid=0`). This guarantees that the same source files always produce the same layer digest on every build on the same machine.

---

## Image Format

Each image is stored as a JSON manifest in `~/.docksmith/images/<name>:<tag>.json`:

```json
{
  "name": "myapp",
  "tag": "latest",
  "digest": "sha256:dcd0bdde2a31...",
  "created": "2026-04-15T14:25:48.778059+00:00",
  "config": {
    "Env": ["APP_ENV=production"],
    "Cmd": ["/bin/sh", "/app/app.sh"],
    "WorkingDir": "/app"
  },
  "layers": [
    {
      "digest": "sha256:9d42ac220bb5...",
      "size": 4096,
      "createdBy": "import base_fs.tar"
    },
    {
      "digest": "sha256:f016e59837a6...",
      "size": 10240,
      "createdBy": "COPY app.sh ."
    },
    {
      "digest": "sha256:84ff92691f90...",
      "size": 10240,
      "createdBy": "RUN /bin/sh -c \"echo build complete\""
    }
  ]
}
```

The manifest `digest` is computed by serialising the manifest with `digest=""`, SHA-256-hashing the result, then writing `"sha256:<hash>"`. This means the digest reflects a stable canonical form.

Each layer entry contains:
- `digest` — SHA-256 of the tar file's raw bytes, prefixed `sha256:`
- `size` — byte size of the tar file on disk
- `createdBy` — the instruction that produced this layer

Layers are stored as tar archives in `~/.docksmith/layers/<digest>.tar`, named by their content hash. Identical filesystem content produces the same digest and maps to one file on disk. Layers are immutable once written.

---

## Container Runtime & Isolation

### How a container is started

1. All layer tars are extracted in order into a temporary directory. Later layers overwrite earlier ones at the same path (delta model).
2. A child process is forked.
3. The child calls `unshare(CLONE_NEWNS | CLONE_NEWPID | CLONE_NEWUTS)` via `ctypes` into `libc.so.6` — creating new mount, PID, and UTS namespaces.
4. The child calls `chroot()` into the assembled temporary directory.
5. The child `chdir()`s to the image's `WorkingDir`.
6. All image `ENV` values are injected into the environment, with any `-e` overrides applied on top.
7. The command is exec'd via `/bin/sh -c`.
8. The parent waits for the child to exit, prints the exit code, and cleans up the temporary directory.

### Why this satisfies the isolation requirement

- The process's filesystem root is the image directory — it cannot access host paths.
- `CLONE_NEWNS` gives the process its own mount namespace so host mounts are invisible.
- `CLONE_NEWPID` gives the process its own PID space.
- A file written inside the container (e.g. `/tmp/foo`) goes into the temporary rootfs directory, which is deleted on exit. It never appears on the host filesystem.

**The same `run_isolated()` function is used for both `RUN` during build and `docksmith run`** — one isolation primitive, two places.

### RUN delta layers

After a `RUN` command executes inside the isolated rootfs, Docksmith diffs the filesystem (comparing file mtimes and sizes before and after) and tars only the changed or added files as a delta layer. This mirrors how Docker's overlay filesystem works.

---

## Sample App Demo

The included sample app demonstrates all six instructions and all eight demo criteria.

**Cold build — all steps CACHE MISS:**
```bash
sudo python3 docksmith.py build -t myapp:latest .
```

**Warm build — all steps CACHE HIT:**
```bash
sudo python3 docksmith.py build -t myapp:latest .
```

**Cache invalidation — edit a source file, steps above are HIT, steps at and below are MISS:**
```bash
echo '#!/bin/sh
echo "Edited!"
echo "APP_ENV = $APP_ENV"' > app.sh

sudo python3 docksmith.py build -t myapp:latest .
```

**List images:**
```bash
sudo python3 docksmith.py images
```

**Run container:**
```bash
sudo python3 docksmith.py run myapp:latest
```

**Env override:**
```bash
sudo python3 docksmith.py run -e APP_ENV=development myapp:latest
```

**Isolation test — file written inside must not appear on host:**
```bash
sudo python3 docksmith.py run myapp:latest
ls /tmp/containerfile.txt && echo "FAIL" || echo "PASS - file not on host"
```

**Remove image:**
```bash
sudo python3 docksmith.py rmi myapp:latest
sudo python3 docksmith.py images
```

---

## Design Decisions

**Single file, no daemon.** All state is on disk. There is no background process. Every command reads and writes `~/.docksmith/` directly.

**Content addressing.** Layers are named by the SHA-256 of their tar contents, not by a sequential ID. Identical content maps to one file on disk, naturally deduplicated.

**Delta layers, not snapshots.** Each `COPY` and `RUN` stores only the files it added or modified, not a full snapshot of the filesystem. This keeps layer sizes small and matches how production container runtimes work.

**Reproducibility.** Tar entries are always added in sorted order with zeroed timestamps. The same Docksmithfile and the same source files will produce byte-for-byte identical layer digests on every build on the same machine.

**One isolation primitive.** `run_isolated()` is called for both `RUN` during build and `docksmith run`. There is no separate code path for build-time execution — the same namespace + chroot mechanism is used in both places.

**No network access during build or run.** Base images are imported once during setup. After that, all operations are fully offline.
