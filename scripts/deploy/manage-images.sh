#!/bin/bash
# scripts/deploy/manage-images.sh - Artifact Registry management utility
# Usage: ./scripts/deploy/manage-images.sh [list|delete|prune|nuke]

set -e

PROJECT_ID="assetrx-slr"
REGION="us-east1"
REPO="griidai-docker"
IMAGE_NAME="griidai-runner"
IMAGE_BASE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${REPO}/${IMAGE_NAME}"

# ANSI Colors for better UI
GREEN='\033[0;32m'
RED='\033[0;31m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

usage() {
    echo -e "${BLUE}GriidAi Artifact Registry Manager${NC}"
    echo "Usage: $0 <command> [args]"
    echo ""
    echo "Commands:"
    echo "  list             List all images in the registry"
    echo "  delete <tag>     Delete a specific image tag (e.g. a SHA)"
    echo "  prune <count>    Keep only the <count> most recent images, delete the rest"
    echo "  nuke             Delete EVERYTHING except the 'latest' tag"
    echo ""
}

list_images() {
    echo -e "${BLUE}Listing images for ${IMAGE_BASE}...${NC}"
    gcloud artifacts docker images list "$IMAGE_BASE" \
        --sort-by="~CREATE_TIME" \
        --format="table(format('{0}:{1}',package,tag),create_time.date(tz=LOCAL),version)"
}

delete_image() {
    local tag=$1
    if [ -z "$tag" ]; then
        echo -e "${RED}Error: Tag required.${NC}"
        exit 1
    fi
    echo -e "${YELLOW}Deleting image tag: ${tag}...${NC}"
    gcloud artifacts docker images delete "${IMAGE_BASE}:${tag}" --quiet
    echo -e "${GREEN}Deleted ${tag} successfully.${NC}"
}

prune_images() {
    local keep_count=$1
    if [ -z "$keep_count" ]; then
        echo -e "${RED}Error: Keep count required (e.g. prune 5).${NC}"
        exit 1
    fi

    echo -e "${YELLOW}Pruning registry. Keeping latest ${keep_count} versions...${NC}"
    
    # Get list of digests to delete (sorted by time, skipping the first N)
    # We delete by DIGEST to ensure all tags associated with old versions are cleared
    DIGESTS=$(gcloud artifacts docker images list "$IMAGE_BASE" \
        --sort-by="~CREATE_TIME" \
        --format="value(version)" | tail -n +$((keep_count + 1)))

    if [ -z "$DIGESTS" ]; then
        echo -e "${GREEN}Nothing to prune.${NC}"
        return
    fi

    for digest in $DIGESTS; do
        echo -e "${RED}Nuking old version: ${digest}${NC}"
        gcloud artifacts docker images delete "${IMAGE_BASE}@${digest}" --delete-tags --quiet
    done

    echo -e "${GREEN}Pruning complete.${NC}"
}

nuke_registry() {
    echo -e "${RED}⚠️  WARNING: You are about to delete ALL images except 'latest' and 'builder-cache'.${NC}"
    read -p "Are you absolutely sure? (y/N): " confirm
    if [[ $confirm != [yY] ]]; then
        echo "Aborted."
        exit 0
    fi

    # Find all versions that ARE NOT tagged as latest or builder-cache
    DIGESTS=$(gcloud artifacts docker images list "$IMAGE_BASE" \
        --filter="NOT tags:latest AND NOT tags:builder-cache" \
        --format="value(version)")

    for digest in $DIGESTS; do
        echo -e "${RED}Nuking version: ${digest}${NC}"
        gcloud artifacts docker images delete "${IMAGE_BASE}@${digest}" --delete-tags --quiet
    done

    echo -e "${GREEN}Registry nuked. Only 'latest' remains.${NC}"
}

case "$1" in
    list)
        list_images
        ;;
    delete)
        delete_image "$2"
        ;;
    prune)
        prune_images "$2"
        ;;
    nuke)
        nuke_registry
        ;;
    *)
        usage
        exit 1
        ;;
esac
