#!/bin/bash
# Run ONCE by an authorized project administrator in Cloud Shell or with gcloud.
# Creates a new dedicated reader. Never grants impersonation over an existing account.
set -euo pipefail
if [[ "$#" -ne 2 ]] || ! [[ "$1" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ && "$2" =~ ^[^[:space:]]+@[^[:space:]]+$ ]]; then
    echo "Usage: bash setup-reader.sh PROJECT_ID COLAB_USER_EMAIL" >&2
    exit 2
fi
project="$1"
operator="$2"
name="colab-data-reader"
account="$name@$project.iam.gserviceaccount.com"
command -v gcloud >/dev/null || { echo "Use Google Cloud Shell or install gcloud" >&2; exit 1; }
gcloud services enable iam.googleapis.com iamcredentials.googleapis.com drive.googleapis.com --project="$project"
gcloud iam service-accounts create "$name" --display-name="Colab dataset reader" --project="$project"
for attempt in 1 2 3 4 5; do
    if gcloud iam service-accounts add-iam-policy-binding "$account" --project="$project" \
        --member="user:$operator" --role=roles/iam.serviceAccountTokenCreator --condition=None --quiet; then
        echo "Share ONLY the dataset folders with $account as Viewer."
        echo "Mac: ~/.local/bin/colab-agent drive-init $account"
        exit 0
    fi
    sleep 5
done
echo "Reader created but grant failed. Check permissions and retry the binding only." >&2
exit 1
