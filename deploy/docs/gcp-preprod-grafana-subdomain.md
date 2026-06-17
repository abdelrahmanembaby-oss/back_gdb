# Preprod Grafana Subdomain And TLS Guide

## Goal

Publish Grafana from the preprod observability VM on a dedicated subdomain such as `preprod-grafana.griidai.com` with HTTPS.

This is optional. The current preprod baseline keeps Grafana private and reachable through IAP SSH tunneling. Use this guide only if you intentionally want a public Grafana endpoint for a shared preprod review workflow.

These steps assume `griidai.com` is using GoDaddy DNS or GoDaddy nameservers. If DNS is hosted elsewhere, create the same record in that DNS provider instead.

## Recommended shape

- keep Grafana itself bound to `127.0.0.1:3000` on the VM
- reserve a static external IP for the observability VM
- attach the IP to the VM after the VM is already created
- allow inbound `80` and `443` only to the observability VM network tag
- run a reverse proxy on the VM that forwards `preprod-grafana.griidai.com` to `127.0.0.1:3000`
- create a GoDaddy `A` record for `preprod-grafana`
- let the reverse proxy obtain and renew the TLS certificate

## Security note

If you expose Grafana publicly, keep all of these controls enabled:

- Grafana login
- reverse-proxy basic auth
- strong passwords
- HTTPS only

Do not remove the Grafana admin login just because the reverse proxy is in front of it.

## 1. Load the preprod config and choose the hostname

Run from the backend repository root:

```bash
CONFIG_FILE="deploy/env/preprod/config.env"
set -a
source "$CONFIG_FILE"
set +a

SUBDOMAIN="preprod-grafana"
DOMAIN_NAME="griidai.com"
FULL_DOMAIN="${SUBDOMAIN}.${DOMAIN_NAME}"
STATIC_IP_NAME="${RESOURCE_PREFIX}-grafana-ip"
WEB_FIREWALL_RULE="${OBSERVABILITY_NETWORK_TAG}-allow-web"
```

## 2. Reserve and attach a static external IP

The observability VM is created by default with `--no-address`, so this step is the intentional switch from private-only access to public DNS access.

```bash
gcloud config set project "$PROJECT_ID"

gcloud compute addresses describe "$STATIC_IP_NAME" \
  --region "$REGION" >/dev/null 2>&1 || \
gcloud compute addresses create "$STATIC_IP_NAME" \
  --region "$REGION"

GRAFANA_IP="$(gcloud compute addresses describe "$STATIC_IP_NAME" \
  --region "$REGION" \
  --format='value(address)')"

if ! gcloud compute instances describe "$OBSERVABILITY_VM_NAME" \
  --zone "$ZONE" \
  --format='value(networkInterfaces[0].accessConfigs[0].natIP)' | grep -q .; then
  gcloud compute instances add-access-config "$OBSERVABILITY_VM_NAME" \
    --zone "$ZONE" \
    --access-config-name="External NAT" \
    --address "$GRAFANA_IP"
fi

echo "$GRAFANA_IP"
```

## 3. Open firewall access for HTTPS

```bash
gcloud compute firewall-rules describe "$WEB_FIREWALL_RULE" >/dev/null 2>&1 || \
gcloud compute firewall-rules create "$WEB_FIREWALL_RULE" \
  --network "$NETWORK" \
  --allow tcp:80,tcp:443 \
  --target-tags "$OBSERVABILITY_NETWORK_TAG"
```

This keeps web access limited to VMs that carry the observability network tag.

## 4. Generate a Caddy basic-auth password hash

Use a strong password that is separate from the Grafana admin password.

```bash
docker run --rm caddy:2 caddy hash-password --plaintext 'CHANGE_ME_TO_A_STRONG_PASSWORD'
```

Copy the generated hash for the next step.

## 5. Create the reverse-proxy config on the VM

Prepare directories:

```bash
gcloud compute ssh "$OBSERVABILITY_VM_NAME" \
  --zone "$ZONE" \
  --tunnel-through-iap \
  --command "sudo mkdir -p /opt/griidai-observability/caddy /var/lib/caddy/data /var/lib/caddy/config"
```

Create `/opt/griidai-observability/caddy/Caddyfile` on the VM with this content:

```caddyfile
preprod-grafana.griidai.com {
    encode gzip

    basicauth /* {
        admin REPLACE_WITH_CADDY_HASH
    }

    reverse_proxy 127.0.0.1:3000
}
```

You can create or update it with:

```bash
gcloud compute ssh "$OBSERVABILITY_VM_NAME" \
  --zone "$ZONE" \
  --tunnel-through-iap
```

Then, on the VM:

```bash
sudo tee /opt/griidai-observability/caddy/Caddyfile > /dev/null
```

Paste the Caddyfile content, then press `Ctrl+D`.

## 6. Run Caddy on the VM

Grafana currently listens on `127.0.0.1:3000` on the VM host. Because of that, Caddy must either run with host networking or be installed directly on the host. The simplest option here is to run the Caddy container with `--network host`.

```bash
gcloud compute ssh "$OBSERVABILITY_VM_NAME" \
  --zone "$ZONE" \
  --tunnel-through-iap \
  --command "sudo docker rm -f griidai-caddy >/dev/null 2>&1 || true && sudo docker run -d \
    --name griidai-caddy \
    --restart unless-stopped \
    --network host \
    -v /opt/griidai-observability/caddy/Caddyfile:/etc/caddy/Caddyfile:ro \
    -v /var/lib/caddy/data:/data \
    -v /var/lib/caddy/config:/config \
    caddy:2"
```

## 7. Create the GoDaddy DNS record

In GoDaddy DNS for `griidai.com`, create this record:

- `Type`: `A`
- `Name`: `preprod-grafana`
- `Value`: the static external IP from step 2
- `TTL`: default or `1 hour`

That makes `preprod-grafana.griidai.com` resolve to the observability VM.

## 8. Wait for DNS and automatic certificate issuance

Once the DNS record resolves to the VM and ports `80` and `443` are reachable, Caddy will request and renew the HTTPS certificate automatically.

## 9. Verify the endpoint

After DNS starts resolving:

```bash
curl -I "http://${FULL_DOMAIN}"
curl -I "https://${FULL_DOMAIN}"
```

Check the reverse-proxy logs if needed:

```bash
gcloud compute ssh "$OBSERVABILITY_VM_NAME" \
  --zone "$ZONE" \
  --tunnel-through-iap \
  --command "sudo docker logs griidai-caddy --tail 200"
```

Validate that Grafana is reachable on the VM host before testing the public hostname:

```bash
gcloud compute ssh "$OBSERVABILITY_VM_NAME" \
  --zone "$ZONE" \
  --tunnel-through-iap \
  --command "curl -I http://127.0.0.1:3000"
```

Check the Grafana container logs if the reverse proxy works but the dashboard does not load:

```bash
gcloud compute ssh "$OBSERVABILITY_VM_NAME" \
  --zone "$ZONE" \
  --tunnel-through-iap \
  --command "sudo docker logs griidai-grafana --tail 200"
```

## 10. Roll back to private-only access

If you want to return Grafana to private-only access:

- stop and remove the `griidai-caddy` container
- remove the public firewall rule
- remove the external IP from the VM
- delete the GoDaddy `A` record

The existing IAP tunnel flow will continue to work.
