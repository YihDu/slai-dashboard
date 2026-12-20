#!/usr/bin/env bash
# Universal Multi-Profile SenseCore (SLAI) ACP Submitter
# Supports submitting under your own profile (--profile default) or a teammate's profile (--profile friend1),
# while mounting a shared AFS volume and reusing a shared Conda environment & codebase.
set -euo pipefail

PROFILE="default"
WORKSPACE="${SLAI_WORKSPACE:-share-space}"
CLUSTER="${SLAI_CLUSTER:-share-cluster}"
GPUS="4"
NAME="slai-job"
CMD=""
QUOTA_TYPE="reserved"
PRIORITY="normal"
OWNER_UID="${SLAI_OWNER_UID:-}"
AFS_VOL_ID="${SLAI_AFS_VOL_ID:-}"
CONDA_ENV="${SLAI_CONDA_ENV:-}"
WORKDIR="${SLAI_WORKDIR:-}"
IMAGE="${SLAI_IMAGE:-registry.cn-sh-01g.sensecore.cn/lepton-trainingjob/ngc-pytorch:25.06-cu12.9-py3.12-ubuntu24.04}"
DRY_RUN=0

while (($#)); do
  case "$1" in
    --profile) PROFILE="$2"; shift 2 ;;
    --workspace) WORKSPACE="$2"; shift 2 ;;
    --cluster) CLUSTER="$2"; shift 2 ;;
    --gpus) GPUS="$2"; shift 2 ;;
    --name) NAME="$2"; shift 2 ;;
    --cmd) CMD="$2"; shift 2 ;;
    --quota-type) QUOTA_TYPE="$2"; shift 2 ;;
    --priority) PRIORITY="$2"; shift 2 ;;
    --owner-uid) OWNER_UID="$2"; shift 2 ;;
    --afs-vol-id) AFS_VOL_ID="$2"; shift 2 ;;
    --conda-env) CONDA_ENV="$2"; shift 2 ;;
    --workdir) WORKDIR="$2"; shift 2 ;;
    --image) IMAGE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help)
      cat <<'USAGE'
Usage: ./slai_submit.sh [options] --cmd '<command>'

Options:
  --profile <name>        SCO profile name (default: default)
  --workspace <name>      SenseCore workspace (default: share-space)
  --cluster <name>        AEC2 cluster (share-cluster, computing-cluster-5090-01g, etc.)
  --gpus <0|1|2|4|8>      GPU count (default: 4)
  --name <job-name>       ACP job display name
  --cmd '<command>'       Shell command to run inside the container (required)
  --quota-type <type>     reserved | spot (default: reserved)
  --priority <prio>       normal | high | highest (default: normal)
  --owner-uid <uid>       AFS owner directory under /mnt/afs/<uid> (auto-detected if omitted)
  --afs-vol-id <uuid>     AFS volume UUID to mount at /mnt/afs (auto-detected if omitted)
  --conda-env <name>      Optional Conda env name under /mnt/afs/<uid>/miniconda3/envs/<name>
  --workdir <path>        Optional working directory inside container
  --image <url>           Container image URL
  --dry-run               Print the sco command without submitting
USAGE
      exit 0 ;;
    *) echo "Unknown flag: $1" >&2; exit 2 ;;
  esac
done

[[ -n "$CMD" ]] || { echo "Error: --cmd is required" >&2; exit 2; }

SCO_RUN=(env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY sco)

# Auto-detect OWNER_UID from default profile if not specified
if [[ -z "$OWNER_UID" ]]; then
  OWNER_UID=$("${SCO_RUN[@]}" --profile default config list 2>/dev/null | sed -n "s/^username = '\([^']*\)'.*/\1/p" | head -n 1 || true)
fi

# Auto-detect active AFS volume with the most free space if not specified
if [[ -z "$AFS_VOL_ID" ]]; then
  AFS_VOL_ID=$("${SCO_RUN[@]}" --profile "$PROFILE" afs volume list 2>/dev/null | awk '
    /^[[:space:]]*[0-9a-f-]+/ {
      tot=$4; used=$5; gsub(/TB/, "", tot); gsub(/TB/, "", used);
      free = tot - used;
      if (free > best) { best = free; id = $1; }
    }
    END { print id }
  ' || true)
fi

if [[ "$CLUSTER" == "computing-cluster-5090-01g" || "$CLUSTER" == "debug-cluster-5090" ]]; then
  case "$GPUS" in
    1) SPEC="n12lp.nn.i10a.1" ;;
    2) SPEC="n12lp.nn.i10a.2" ;;
    4) SPEC="n12lp.nn.i10a.4" ;;
    *) echo "Unsupported 5090 GPU count: $GPUS (use 1, 2, or 4)" >&2; exit 2 ;;
  esac
elif [[ "$CLUSTER" == "computing-cluster-01g-02" ]]; then
  case "$GPUS" in
    1) SPEC="N6lS.Iu.I10.1.8c128g" ;;
    *) echo "Unsupported computing-cluster-01g-02 GPU count: $GPUS (use 1)" >&2; exit 2 ;;
  esac
else
  case "$GPUS" in
    0) SPEC="n6ls.iu.i40.8c32g" ;;
    1) SPEC="n6ls.iu.i40.1.8c128g" ;;
    2) SPEC="n6ls.iu.i40.2" ;;
    4) SPEC="n6ls.iu.i40.4" ;;
    8) SPEC="n6ls.iu.i40.8" ;;
    *) echo "Unsupported H100 GPU count: $GPUS (use 0, 1, 2, 4, or 8)" >&2; exit 2 ;;
  esac
fi

WORKER_LINES=(
  "set -euo pipefail"
  "unset PIP_CONSTRAINT || true"
)
if [[ -n "$OWNER_UID" ]]; then
  WORKER_LINES+=(
    "export BASE=\"/mnt/afs/${OWNER_UID}\""
    "export HF_HOME=\"\${BASE}/cache/hf\""
    "export TORCH_HOME=\"\${BASE}/cache/torch\""
  )
  if [[ -n "$CONDA_ENV" ]]; then
    WORKER_LINES+=("export PATH=\"\${BASE}/miniconda3/envs/${CONDA_ENV}/bin:\$PATH\"")
  fi
fi
WORKER_LINES+=(
  "export HF_ENDPOINT=\"https://hf-mirror.com\""
  "export HF_HUB_DISABLE_XET=1"
  "export HF_HUB_ENABLE_HF_TRANSFER=0"
  "export NCCL_DEBUG=WARN"
)
if [[ -n "$WORKDIR" ]]; then
  WORKER_LINES+=("cd \"${WORKDIR}\"")
fi
WORKER_LINES+=("${CMD}")

WORKER_SCRIPT=$(printf '%s\n' "${WORKER_LINES[@]}")

FULL_CMD=(
  "${SCO_RUN[@]}" --profile "$PROFILE" acp jobs create
  --workspace-name "$WORKSPACE"
  --aec2-name "$CLUSTER"
  --job-name "$NAME"
  --training-framework pytorch
  --worker-nodes 1
  --worker-spec "$SPEC"
  --priority "$PRIORITY"
  --quota-type "$QUOTA_TYPE"
  --container-image-url "$IMAGE"
)
if [[ -n "$AFS_VOL_ID" ]]; then
  FULL_CMD+=(--storage-mount "${AFS_VOL_ID}:/mnt/afs")
fi
FULL_CMD+=(
  --command "bash <<'SLAI_JOB'
${WORKER_SCRIPT}
SLAI_JOB"
)

if (( DRY_RUN )); then
  printf '%q ' "${FULL_CMD[@]}"
  echo ""
  exit 0
fi

exec "${FULL_CMD[@]}"
