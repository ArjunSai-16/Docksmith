#!/usr/bin/env python3

import sys
import json
import os
import shutil
import tarfile
import hashlib
import subprocess
import datetime
import glob
import ctypes
import tempfile
import time

VALID_INSTRUCTIONS = {"FROM", "COPY", "RUN", "WORKDIR", "ENV", "CMD"}

LAYERS_DIR = os.path.expanduser("~/.docksmith/layers")
IMAGES_DIR = os.path.expanduser("~/.docksmith/images")
CACHE_DIR  = os.path.expanduser("~/.docksmith/cache")

os.makedirs(LAYERS_DIR, exist_ok=True)
os.makedirs(IMAGES_DIR, exist_ok=True)
os.makedirs(CACHE_DIR,  exist_ok=True)


# =============================================================================
# PARSER
# =============================================================================

def parse_docksmithfile(filepath="Docksmithfile"):
    instructions = []

    with open(filepath, "r") as f:
        lines = f.readlines()

    for line_no, raw_line in enumerate(lines, 1):
        line = raw_line.strip()

        if not line or line.startswith("#"):
            continue

        parts = line.split()
        instruction = parts[0].upper()

        if instruction not in VALID_INSTRUCTIONS:
            raise Exception(f"[Line {line_no}] Unknown instruction: {parts[0]}")

        if instruction == "FROM":
            image_ref = parts[1]
            if ":" in image_ref:
                img_name, img_tag = image_ref.rsplit(":", 1)
            else:
                img_name, img_tag = image_ref, "latest"
            instructions.append({"type": "FROM", "image": img_name, "tag": img_tag})

        elif instruction == "COPY":
            if len(parts) < 3:
                raise Exception(f"[Line {line_no}] COPY requires <src> <dest>")
            # Everything between COPY and the last token is src pattern(s);
            # last token is dest. Simple two-arg form: COPY <src> <dest>.
            src_pattern = parts[1]
            dest        = parts[2]
            instructions.append({
                "type": "COPY",
                "src":  src_pattern,
                "dest": dest,
                "raw":  line,
            })

        elif instruction == "RUN":
            command = raw_line.strip()[4:].strip()
            instructions.append({"type": "RUN", "command": command, "raw": line})

        elif instruction == "WORKDIR":
            if len(parts) < 2:
                raise Exception(f"[Line {line_no}] WORKDIR requires a path")
            instructions.append({"type": "WORKDIR", "path": parts[1], "raw": line})

        elif instruction == "ENV":
            if len(parts) < 2 or "=" not in parts[1]:
                raise Exception(f"[Line {line_no}] ENV requires KEY=VALUE")
            key, value = parts[1].split("=", 1)
            instructions.append({"type": "ENV", "key": key, "value": value, "raw": line})

        elif instruction == "CMD":
            value = line[3:].strip()
            if not value.startswith("["):
                raise Exception(f"[Line {line_no}] CMD must be a JSON array")
            try:
                command = json.loads(value)
            except json.JSONDecodeError as e:
                raise Exception(f"[Line {line_no}] CMD JSON parse error: {e}")
            instructions.append({"type": "CMD", "command": command, "raw": line})

    return instructions


# =============================================================================
# LAYER CREATION  (reproducible: sorted entries, zeroed timestamps)
# =============================================================================

def _tar_add_sorted(tar, source_dir):
    """Add all files under source_dir in sorted order with zeroed timestamps."""
    entries = []
    for root, dirs, files in os.walk(source_dir):
        dirs.sort()   # walk subdirectories in sorted order
        for fname in sorted(files):
            full = os.path.join(root, fname)
            arcname = os.path.relpath(full, source_dir)
            entries.append((full, arcname))
        # Also add directory entries
        for d in dirs:
            full = os.path.join(root, d)
            arcname = os.path.relpath(full, source_dir)
            entries.append((full, arcname))

    for full, arcname in sorted(entries, key=lambda x: x[1]):
        info = tar.gettarinfo(full, arcname=arcname)
        # Zero all timestamps for reproducibility
        info.mtime = 0
        info.uid   = 0
        info.gid   = 0
        info.uname = ""
        info.gname = ""
        if info.isreg():
            with open(full, "rb") as fobj:
                tar.addfile(info, fobj)
        else:
            tar.addfile(info)


def create_layer(source_dir, created_by=""):
    """Create a content-addressed tar layer from source_dir. Returns (digest_hex, size_bytes)."""
    tar_temp = tempfile.mktemp(suffix=".tar", prefix="docksmith_layer_")
    try:
        with tarfile.open(tar_temp, "w") as tar:
            _tar_add_sorted(tar, source_dir)

        with open(tar_temp, "rb") as f:
            raw = f.read()

        digest = hashlib.sha256(raw).hexdigest()
        size   = len(raw)

        final_path = os.path.join(LAYERS_DIR, f"{digest}.tar")
        if not os.path.exists(final_path):
            shutil.move(tar_temp, final_path)
        else:
            os.remove(tar_temp)

        print(f"  → Layer sha256:{digest[:12]}  ({size} bytes)")
        return digest, size
    except Exception:
        if os.path.exists(tar_temp):
            os.remove(tar_temp)
        raise


# =============================================================================
# CACHE
# =============================================================================

def _env_state_string(env_vars):
    """Sorted key=value pairs, deterministic."""
    return ",".join(f"{k}={v}" for k, v in sorted(env_vars.items()))


def _copy_file_hashes(src_pattern, context_dir):
    """SHA-256 of each source file matched by glob, in sorted path order."""
    matched = sorted(glob.glob(os.path.join(context_dir, src_pattern), recursive=True))
    h = hashlib.sha256()
    for path in matched:
        if os.path.isfile(path):
            with open(path, "rb") as f:
                h.update(path.encode())
                h.update(f.read())
    return h.hexdigest()


def cache_key(prev_digest, inst, workdir, env_vars, context_dir=""):
    """
    Deterministic cache key per spec:
      prev_layer_digest + instruction_text + workdir + sorted_env + (COPY: file hashes)
    """
    parts = [
        prev_digest,
        inst.get("raw", str(inst)),
        workdir,
        _env_state_string(env_vars),
    ]
    if inst["type"] == "COPY":
        parts.append(_copy_file_hashes(inst["src"], context_dir))
    raw = "|".join(parts).encode()
    return hashlib.sha256(raw).hexdigest()


def cache_read(key):
    """Return stored layer digest + size if cache hit, else None."""
    path = os.path.join(CACHE_DIR, key)
    if not os.path.exists(path):
        return None
    with open(path) as f:
        try:
            return json.load(f)   # {"digest": "...", "size": ..., "created_by": "..."}
        except Exception:
            return None


def cache_write(key, digest, size, created_by):
    path = os.path.join(CACHE_DIR, key)
    with open(path, "w") as f:
        json.dump({"digest": digest, "size": size, "created_by": created_by}, f)


# =============================================================================
# ISOLATION  (Linux namespaces: new mount + pid namespace, then chroot)
# =============================================================================
# We use unshare(CLONE_NEWNS | CLONE_NEWPID) so the child process cannot see
# host mounts and has its own PID space.  We then chroot into the assembled
# rootfs.  This is the single isolation primitive used for both RUN (build)
# and `docksmith run`.

CLONE_NEWNS  = 0x00020000
CLONE_NEWPID = 0x20000000
CLONE_NEWUTS = 0x04000000

def _unshare(flags):
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    rc = libc.unshare(ctypes.c_int(flags))
    if rc != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, os.strerror(errno))


def run_isolated(command, rootfs, workdir="/", env=None, shell=True):
    """
    Run `command` inside `rootfs` using unshare + chroot.
    Returns the subprocess return code.

    Strategy:
      1. Fork a child.
      2. Child calls unshare(CLONE_NEWNS | CLONE_NEWPID | CLONE_NEWUTS).
      3. Child chroots into rootfs, chdir to workdir, execs the command.
      4. Parent waits.

    We use a small Python re-exec so we can do the unshare before exec'ing
    the actual command without needing any C helper binary.
    """
    if env is None:
        env = os.environ.copy()

    # Encode the execution plan as JSON and pass it through an env variable
    # to a child Python process that will do the unshare+chroot.
    plan = json.dumps({
        "rootfs":  rootfs,
        "workdir": workdir,
        "command": command,
        "shell":   shell,
    })

    # The child script: unshare, chroot, exec.
    child_script = r"""
import sys, os, ctypes, json, subprocess

CLONE_NEWNS  = 0x00020000
CLONE_NEWPID = 0x20000000
CLONE_NEWUTS = 0x04000000

def unshare(flags):
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    rc = libc.unshare(ctypes.c_int(flags))
    if rc != 0:
        import errno as errnomod
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))

plan = json.loads(os.environ.pop("_DOCKSMITH_PLAN"))
rootfs  = plan["rootfs"]
workdir = plan["workdir"]
command = plan["command"]
shell   = plan["shell"]

try:
    unshare(CLONE_NEWNS | CLONE_NEWPID | CLONE_NEWUTS)
except OSError as e:
    # Fallback: if we lack privileges for full namespace isolation,
    # at minimum do chroot (requires root) and warn.
    sys.stderr.write(f"[docksmith] WARNING: namespace unshare failed ({e}); falling back to chroot-only\n")

# chroot requires root; if not root this will raise PermissionError.
try:
    os.chroot(rootfs)
except PermissionError:
    sys.stderr.write(
        "[docksmith] ERROR: chroot requires root. Re-run with sudo or grant CAP_SYS_CHROOT.\n"
    )
    sys.exit(1)

# Set working directory inside the new root
wd = workdir.lstrip("/") or "."
try:
    os.chdir("/" + wd)
except FileNotFoundError:
    os.chdir("/")

# Exec the command
if shell:
    args = ["/bin/sh", "-c", command]
else:
    args = command if isinstance(command, list) else [command]

os.execvpe(args[0], args, dict(os.environ))
"""

    child_env = env.copy()
    child_env["_DOCKSMITH_PLAN"] = plan

    proc = subprocess.run(
        [sys.executable, "-c", child_script],
        env=child_env,
    )
    return proc.returncode


# =============================================================================
# BASE IMAGE LOADING
# =============================================================================

def load_base_image(name, tag):
    """Extract base image layers into temp_dir. Returns list of layer dicts."""
    manifest_path = os.path.join(IMAGES_DIR, f"{name}:{tag}.json")
    if not os.path.exists(manifest_path):
        print(f"ERROR: Base image '{name}:{tag}' not found in local store.")
        print("Import it first with: docksmith import <tarball> <name:tag>")
        sys.exit(1)

    with open(manifest_path) as f:
        manifest = json.load(f)

    return manifest


# =============================================================================
# BUILD HANDLERS
# =============================================================================

def handle_from(inst, temp_dir):
    name = inst["image"]
    tag  = inst["tag"]
    manifest = load_base_image(name, tag)

    for layer_entry in manifest.get("layers", []):
        digest = layer_entry["digest"].replace("sha256:", "")
        layer_path = os.path.join(LAYERS_DIR, f"{digest}.tar")
        if not os.path.exists(layer_path):
            print(f"ERROR: Layer {digest[:12]} missing from store.")
            sys.exit(1)
        with tarfile.open(layer_path) as tar:
            tar.extractall(temp_dir)

    print(f"  → Base '{name}:{tag}' loaded ({len(manifest.get('layers', []))} layers)")
    return manifest


def handle_workdir(path, current_workdir, temp_dir):
    if path.startswith("/"):
        new_workdir = path
    else:
        new_workdir = os.path.join(current_workdir, path)

    abs_path = os.path.join(temp_dir, new_workdir.lstrip("/"))
    os.makedirs(abs_path, exist_ok=True)
    print(f"  → WORKDIR: {new_workdir}")
    return new_workdir


def handle_env(key, value):
    print(f"  → ENV {key}={value}")


def handle_copy(inst, temp_dir, current_workdir, context_dir):
    """
    Copy files matching src glob into dest inside temp_dir.
    Creates a delta layer of only the files added/modified.
    Returns (digest, size).
    """
    src_pattern = inst["src"]
    dest        = inst["dest"]

    if dest.startswith("/"):
        dest_in_root = dest.lstrip("/")
    else:
        dest_in_root = os.path.join(current_workdir.lstrip("/"), dest)

    dest_abs = os.path.join(temp_dir, dest_in_root)
    os.makedirs(dest_abs, exist_ok=True)

    matched = sorted(glob.glob(os.path.join(context_dir, src_pattern), recursive=True))
    if not matched:
        raise Exception(f"COPY: no files matched pattern '{src_pattern}'")

    # Track only the files we are adding in this step (delta)
    delta_dir = tempfile.mkdtemp(prefix="docksmith_delta_")
    try:
        for src_path in matched:
            if os.path.isfile(src_path):
                rel = os.path.basename(src_path)
                dst = os.path.join(dest_abs, rel)
                shutil.copy2(src_path, dst)
                # Mirror into delta dir for layer creation
                delta_dest = os.path.join(delta_dir, dest_in_root, rel)
                os.makedirs(os.path.dirname(delta_dest), exist_ok=True)
                shutil.copy2(src_path, delta_dest)
                print(f"  → Copied {os.path.relpath(src_path, context_dir)}")
            elif os.path.isdir(src_path):
                rel = os.path.basename(src_path)
                dst = os.path.join(dest_abs, rel)
                shutil.copytree(src_path, dst, dirs_exist_ok=True)
                delta_dest = os.path.join(delta_dir, dest_in_root, rel)
                shutil.copytree(src_path, delta_dest, dirs_exist_ok=True)
                print(f"  → Copied dir {os.path.relpath(src_path, context_dir)}/")

        digest, size = create_layer(delta_dir, created_by=inst["raw"])
        return digest, size
    finally:
        shutil.rmtree(delta_dir, ignore_errors=True)


def handle_run(inst, temp_dir, current_workdir, env_vars):
    """
    Execute RUN command inside the assembled rootfs (isolated).
    Capture filesystem changes and create a delta layer.
    Returns (digest, size).
    """
    cmd = inst["command"]
    env = os.environ.copy()
    env.update(env_vars)

    print(f"  → RUN: {cmd}")

    # Snapshot file mtimes before run
    before = _snapshot_mtimes(temp_dir)

    rc = run_isolated(cmd, rootfs=temp_dir, workdir=current_workdir, env=env, shell=True)
    if rc != 0:
        raise Exception(f"RUN failed with exit code {rc}: {cmd}")

    # Collect changed/added files as the delta
    after = _snapshot_mtimes(temp_dir)
    changed = _diff_snapshots(before, after, temp_dir)

    delta_dir = tempfile.mkdtemp(prefix="docksmith_run_delta_")
    try:
        for rel_path in changed:
            src = os.path.join(temp_dir, rel_path)
            dst = os.path.join(delta_dir, rel_path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.isfile(src):
                shutil.copy2(src, dst)

        digest, size = create_layer(delta_dir, created_by=inst["raw"])
        return digest, size
    finally:
        shutil.rmtree(delta_dir, ignore_errors=True)


def _snapshot_mtimes(root):
    """Return {rel_path: (mtime, size)} for all files under root."""
    snap = {}
    for dirpath, _, filenames in os.walk(root):
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            rel  = os.path.relpath(full, root)
            try:
                st = os.stat(full)
                snap[rel] = (st.st_mtime, st.st_size)
            except OSError:
                pass
    return snap


def _diff_snapshots(before, after, root):
    """Return list of relative paths that are new or modified."""
    changed = []
    for rel, (mtime, size) in after.items():
        if rel not in before:
            changed.append(rel)
        elif before[rel] != (mtime, size):
            changed.append(rel)
    return changed


# =============================================================================
# MANIFEST
# =============================================================================

def compute_manifest_digest(manifest_dict):
    """
    Spec: serialize with digest="", SHA-256 that, write "sha256:<hash>".
    """
    tmp = dict(manifest_dict)
    tmp["digest"] = ""
    serialized = json.dumps(tmp, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(serialized).hexdigest()


def save_manifest(name, tag, layers, env_vars, cmd, workdir, created=None):
    if created is None:
        created = datetime.datetime.now(datetime.timezone.utc).isoformat()

    manifest = {
        "name":    name,
        "tag":     tag,
        "digest":  "",          # placeholder; computed below
        "created": created,
        "config": {
            "Env":        [f"{k}={v}" for k, v in env_vars.items()],
            "Cmd":        cmd,
            "WorkingDir": workdir,
        },
        "layers": layers,       # list of {"digest": "sha256:...", "size": N, "createdBy": "..."}
    }

    manifest["digest"] = compute_manifest_digest(manifest)

    path = os.path.join(IMAGES_DIR, f"{name}:{tag}.json")
    with open(path, "w") as f:
        json.dump(manifest, f, indent=2)

    short = manifest["digest"].replace("sha256:", "")[:12]
    print(f"\nSuccessfully built sha256:{short}  {name}:{tag}")
    return manifest


# =============================================================================
# BUILD
# =============================================================================

def handle_build():
    # ---- Parse args ----
    no_cache   = "--no-cache" in sys.argv
    tag        = "myapp:latest"
    context_dir = "."

    args = sys.argv[2:]
    i = 0
    while i < len(args):
        if args[i] == "-t" and i + 1 < len(args):
            tag = args[i + 1]
            i += 2
        elif args[i] == "--no-cache":
            i += 1
        elif not args[i].startswith("-"):
            context_dir = args[i]
            i += 1
        else:
            i += 1

    if ":" in tag:
        name, version = tag.rsplit(":", 1)
    else:
        name, version = tag, "latest"

    docksmithfile = os.path.join(context_dir, "Docksmithfile")
    instructions  = parse_docksmithfile(docksmithfile)

    # ---- State ----
    current_workdir = "/"
    env_vars        = {}
    cmd             = None
    layers          = []        # final image layer list (dicts)
    prev_digest     = ""        # digest of the last layer-producing step
    base_created    = None      # created timestamp from a full cache-hit rebuild
    cascade_miss    = False     # once True, all subsequent steps are misses

    temp_dir = tempfile.mkdtemp(prefix="docksmith_build_")
    build_start = time.time()

    print("Starting build...\n")

    total_steps = len(instructions)

    try:
        for step_idx, inst in enumerate(instructions, 1):
            itype = inst["type"]

            # ----------------------------------------------------------------
            # FROM  — not a layer-producing step, no cache check
            # ----------------------------------------------------------------
            if itype == "FROM":
                print(f"Step {step_idx}/{total_steps} : FROM {inst['image']}:{inst['tag']}")
                base_manifest = handle_from(inst, temp_dir)
                # The "prev_digest" for cache purposes is the base manifest digest
                prev_digest = base_manifest.get("digest", "").replace("sha256:", "")
                # Inherit base layers into the image layer list
                layers = list(base_manifest.get("layers", []))
                base_created = base_manifest.get("created")
                continue

            # ----------------------------------------------------------------
            # WORKDIR / ENV / CMD  — config-only, no cache check, no layer
            # ----------------------------------------------------------------
            if itype == "WORKDIR":
                print(f"Step {step_idx}/{total_steps} : WORKDIR {inst['path']}")
                current_workdir = handle_workdir(inst["path"], current_workdir, temp_dir)
                continue

            if itype == "ENV":
                print(f"Step {step_idx}/{total_steps} : ENV {inst['key']}={inst['value']}")
                env_vars[inst["key"]] = inst["value"]
                handle_env(inst["key"], inst["value"])
                continue

            if itype == "CMD":
                print(f"Step {step_idx}/{total_steps} : CMD {inst['command']}")
                cmd = inst["command"]
                print(f"  → CMD set")
                continue

            # ----------------------------------------------------------------
            # COPY / RUN  — layer-producing steps with cache logic
            # ----------------------------------------------------------------
            step_start = time.time()
            key = cache_key(prev_digest, inst, current_workdir, env_vars, context_dir)

            cached = None if (no_cache or cascade_miss) else cache_read(key)

            # Verify the layer file still exists on disk
            if cached:
                layer_digest = cached["digest"].replace("sha256:", "")
                if not os.path.exists(os.path.join(LAYERS_DIR, f"{layer_digest}.tar")):
                    cached = None   # layer file gone → miss + cascade

            if cached:
                print(f"Step {step_idx}/{total_steps} : {itype}  [CACHE HIT]")
                layer_entry = {
                    "digest":    cached["digest"],
                    "size":      cached["size"],
                    "createdBy": cached["created_by"],
                }
                layers.append(layer_entry)
                prev_digest = cached["digest"].replace("sha256:", "")

                # Re-extract the cached layer into temp_dir so later steps see it
                layer_path = os.path.join(LAYERS_DIR, f"{prev_digest}.tar")
                with tarfile.open(layer_path) as tar:
                    tar.extractall(temp_dir)
            else:
                if cached is None and not no_cache and not cascade_miss:
                    print(f"Step {step_idx}/{total_steps} : {itype}  [CACHE MISS]")
                else:
                    print(f"Step {step_idx}/{total_steps} : {itype}  [CACHE MISS]")

                cascade_miss = True   # cascade from this point

                if itype == "COPY":
                    digest, size = handle_copy(inst, temp_dir, current_workdir, context_dir)
                elif itype == "RUN":
                    digest, size = handle_run(inst, temp_dir, current_workdir, env_vars)
                else:
                    continue

                full_digest  = f"sha256:{digest}"
                layer_entry  = {
                    "digest":    full_digest,
                    "size":      size,
                    "createdBy": inst["raw"],
                }
                layers.append(layer_entry)
                prev_digest = digest

                if not no_cache:
                    cache_write(key, full_digest, size, inst["raw"])

            elapsed = time.time() - step_start
            print(f"     ({elapsed:.2f}s)")

    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    total_elapsed = time.time() - build_start

    # If ALL steps were cache hits, preserve the original created timestamp
    # so the manifest digest remains identical across rebuilds.
    created = base_created if not cascade_miss else None

    manifest = save_manifest(name, version, layers, env_vars, cmd, current_workdir, created)
    print(f"Total time: {total_elapsed:.2f}s")


# =============================================================================
# RUN
# =============================================================================

def handle_run_container():
    # Parse: docksmith run [-e K=V ...] [--] <name:tag> [cmd ...]
    image    = None
    env_overrides = {}
    override_cmd  = None

    args = sys.argv[2:]
    i = 0
    positional = []
    while i < len(args):
        if args[i] == "-e" and i + 1 < len(args):
            k, v = args[i + 1].split("=", 1)
            env_overrides[k] = v
            i += 2
        elif args[i].startswith("-e="):
            k, v = args[i][3:].split("=", 1)
            env_overrides[k] = v
            i += 1
        elif args[i] == "--":
            positional += args[i + 1:]
            break
        else:
            positional.append(args[i])
            i += 1

    if not positional:
        print("Usage: docksmith run [-e KEY=VALUE] <name:tag> [cmd]")
        return

    image = positional[0]
    if len(positional) > 1:
        override_cmd = positional[1:]

    # Load manifest
    path = os.path.join(IMAGES_DIR, f"{image}.json")
    if not os.path.exists(path):
        print(f"ERROR: Image '{image}' not found.")
        return

    with open(path) as f:
        manifest = json.load(f)

    # Assemble rootfs
    temp_dir = tempfile.mkdtemp(prefix="docksmith_run_")
    try:
        for layer_entry in manifest.get("layers", []):
            digest = layer_entry["digest"].replace("sha256:", "")
            layer_path = os.path.join(LAYERS_DIR, f"{digest}.tar")
            if not os.path.exists(layer_path):
                print(f"ERROR: Layer {digest[:12]} missing from store.")
                return
            with tarfile.open(layer_path) as tar:
                tar.extractall(temp_dir)

        # Build environment
        env = {}
        for env_var in manifest["config"].get("Env", []):
            k, v = env_var.split("=", 1)
            env[k] = v
        env.update(env_overrides)   # -e overrides take precedence

        # Resolve command
        cmd_list = override_cmd or manifest["config"].get("Cmd")
        if not cmd_list:
            print("ERROR: No CMD defined in image and no command given.")
            return

        wd = manifest["config"].get("WorkingDir") or "/"

        print(f"Running {image}\n")

        if isinstance(cmd_list, list):
            command = " ".join(cmd_list)
        else:
            command = cmd_list

        rc = run_isolated(command, rootfs=temp_dir, workdir=wd, env=env, shell=True)
        print(f"\nExited with code {rc}")
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# =============================================================================
# IMPORT  (helper to import a base image tarball into the local store)
# =============================================================================

def handle_import():
    """
    docksmith import <tarball.tar> <name:tag>

    Imports a raw rootfs tar (e.g. Alpine minimal rootfs) as a base image.
    Creates a single layer entry and a manifest in ~/.docksmith/images/.
    """
    if len(sys.argv) < 4:
        print("Usage: docksmith import <tarball.tar> <name:tag>")
        return

    tarball = sys.argv[2]
    ref     = sys.argv[3]

    if ":" in ref:
        name, tag = ref.rsplit(":", 1)
    else:
        name, tag = ref, "latest"

    if not os.path.exists(tarball):
        print(f"ERROR: File not found: {tarball}")
        return

    # Hash the tarball as-is for the layer digest
    with open(tarball, "rb") as f:
        raw = f.read()

    digest = hashlib.sha256(raw).hexdigest()
    size   = len(raw)
    dest   = os.path.join(LAYERS_DIR, f"{digest}.tar")

    if not os.path.exists(dest):
        shutil.copy2(tarball, dest)

    layer_entry = {
        "digest":    f"sha256:{digest}",
        "size":      size,
        "createdBy": f"import {tarball}",
    }

    manifest = save_manifest(name, tag, [layer_entry], {}, None, "/")
    print(f"Imported '{tarball}' as {name}:{tag}")


# =============================================================================
# IMAGES
# =============================================================================

def handle_images():
    print(f"\n{'NAME':<24} {'TAG':<16} {'IMAGE ID':<16} {'CREATED'}")
    print("-" * 76)
    for img_file in sorted(os.listdir(IMAGES_DIR)):
        if not img_file.endswith(".json"):
            continue
        try:
            with open(os.path.join(IMAGES_DIR, img_file)) as f:
                m = json.load(f)
            img_name    = m.get("name", "?")
            img_tag     = m.get("tag",  "?")
            digest_full = m.get("digest", "")
            short_id    = digest_full.replace("sha256:", "")[:12]
            created     = m.get("created", "?")
            print(f"{img_name:<24} {img_tag:<16} {short_id:<16} {created}")
        except Exception:
            print(f"  (corrupt: {img_file})")


# =============================================================================
# RMI
# =============================================================================

def handle_rmi():
    if len(sys.argv) < 3:
        print("Usage: docksmith rmi <name:tag>")
        return

    img = sys.argv[2]
    path = os.path.join(IMAGES_DIR, f"{img}.json")

    if not os.path.exists(path):
        print(f"ERROR: Image '{img}' not found.")
        return

    with open(path) as f:
        manifest = json.load(f)

    # Remove layer files belonging to this image
    removed_layers = 0
    for layer_entry in manifest.get("layers", []):
        digest = layer_entry["digest"].replace("sha256:", "")
        layer_path = os.path.join(LAYERS_DIR, f"{digest}.tar")
        if os.path.exists(layer_path):
            os.remove(layer_path)
            removed_layers += 1

    os.remove(path)
    print(f"Removed {img} (manifest + {removed_layers} layer file(s))")


# =============================================================================
# MAIN
# =============================================================================

def main():
    if len(sys.argv) < 2:
        print("Usage: docksmith <command>")
        print("Commands: build, run, images, rmi, import")
        return

    cmd = sys.argv[1]

    if cmd == "build":
        handle_build()
    elif cmd == "run":
        handle_run_container()
    elif cmd == "images":
        handle_images()
    elif cmd == "rmi":
        handle_rmi()
    elif cmd == "import":
        handle_import()
    else:
        print(f"Unknown command: {cmd}")
        print("Commands: build, run, images, rmi, import")


if __name__ == "__main__":
    main()