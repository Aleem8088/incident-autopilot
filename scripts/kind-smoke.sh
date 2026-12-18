#!/usr/bin/env bash
# Smoke test against a kind cluster where the chart is installed with
# deploy/helm/incident-autopilot/ci/test-values.yaml (dry-run off, demo namespace allowed).
# Sends one Alertmanager-style webhook and checks the deployment really got restarted
# through the Kubernetes API, using the RBAC the chart created.
set -euo pipefail

NS=autopilot
WEBHOOK_TOKEN=kind-webhook-token-not-secret
API_TOKEN=kind-api-token-not-secret
annotation='{.spec.template.metadata.annotations.kubectl\.kubernetes\.io/restartedAt}'

kubectl -n "$NS" port-forward svc/ia-incident-autopilot 18080:8080 >/tmp/port-forward.log 2>&1 &
pf=$!
trap 'kill $pf 2>/dev/null || true' EXIT
for _ in $(seq 1 30); do
  curl -fsS http://127.0.0.1:18080/readyz >/dev/null 2>&1 && break
  sleep 1
done

before=$(kubectl -n demo get deploy web -o jsonpath="$annotation")
echo "restartedAt before: '${before}'"

now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
curl -fsS -X POST http://127.0.0.1:18080/api/v1/alertmanager \
  -H "Authorization: Bearer ${WEBHOOK_TOKEN}" -H 'Content-Type: application/json' \
  --data @- <<EOF
{"version":"4","status":"firing","alerts":[{"status":"firing",
 "labels":{"alertname":"DemoCrashLooping","namespace":"demo","deployment":"web","severity":"critical"},
 "annotations":{"summary":"web is crash looping"},
 "startsAt":"${now}","endsAt":"0001-01-01T00:00:00Z","fingerprint":"kindsmoke0001"}]}
EOF
echo

after=""
for _ in $(seq 1 30); do
  after=$(kubectl -n demo get deploy web -o jsonpath="$annotation")
  [ -n "$after" ] && [ "$after" != "$before" ] && break
  sleep 2
done
echo "restartedAt after: '${after}'"
[ -n "$after" ] && [ "$after" != "$before" ] || { echo "deployment was not restarted"; exit 1; }

kubectl -n demo rollout status deployment/web --timeout=120s

actions=$(curl -fsS -H "Authorization: Bearer ${API_TOKEN}" http://127.0.0.1:18080/api/v1/actions)
echo "$actions"
echo "$actions" | grep -q '"status":"succeeded"' || { echo "action not recorded as succeeded"; exit 1; }
echo "kind smoke test passed"
