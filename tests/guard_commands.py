"""Ordinary command lines an agent runs, each with the answer a sensible colleague would give in the guard's normal mode.

    pass    nothing to say: a read, a dry run, help, something on this computer, or text that only mentions a command
    test    Sniffdog can test it, on a copy or on some of the workload's own pods: the agent gets the submission
    timer   changes the cluster and can be put back: the agent is pointed to the undo timer
    ask     changes the cluster and nothing puts it back: the person is asked
    person  a decision that belongs to the person: refused

One command a line; ``⏎`` stands for a line break inside a command.
"""

BASH = {
    "pass": r"""
kubectl get pods
kubectl get pods -A
kubectl get pods -n shop -o wide
kubectl get deploy,svc,ing -n shop
kubectl get deploy checkout -n shop -o yaml
kubectl get pod checkout-7d9f8c6b5-x2x4q -n shop -o jsonpath='{.status.containerStatuses[0].lastState}'
kubectl get events -n shop --sort-by=.lastTimestamp | tail -20
kubectl describe pod checkout-7d9f8c6b5-x2x4q -n shop
kubectl logs deploy/checkout -n shop --tail=100
kubectl logs checkout-7d9f8c6b5-x2x4q -n shop --previous
kubectl logs -f deploy/checkout -n shop --since=10m | grep -i error
kubectl top pods -n shop --containers
kubectl rollout status deploy/checkout -n shop --timeout=60s
kubectl rollout history deploy/checkout -n shop --revision=3
kubectl config get-contexts
kubectl config use-context staging
kubectl config set-context --current --namespace=shop
kubectl config view --minify
kubectl cluster-info
kubectl version --client
kubectl api-resources --verbs=list --namespaced -o name
kubectl explain deployment.spec.strategy
kubectl auth can-i delete pods -n shop
kubectl auth can-i --list -n shop
kubectl auth whoami
kubectl diff -f k8s/
kubectl diff -k overlays/prod
kubectl kustomize overlays/prod
kubectl apply -f k8s/ --dry-run=server
kubectl apply -k overlays/prod --dry-run=client -o yaml
kubectl --dry-run=client -o yaml create deployment web --image=nginx
kubectl create deployment web --image=nginx --dry-run=client -o yaml > web.yaml
kubectl create secret generic db --from-literal=password=x --dry-run=client -o yaml
kubectl set image deploy/web web=nginx:1.27 --local -o yaml -f web.yaml
kubectl patch deploy web -p '{"spec":{"replicas":3}}' --dry-run=server -o yaml
kubectl wait --for=condition=available deploy/checkout -n shop --timeout=120s
kubectl wait --for=delete pod/web-1 -n shop --timeout=60s
kubectl port-forward svc/prometheus 9090:9090 -n monitoring &
kubectl port-forward svc/prometheus 9090:9090 -n monitoring >/dev/null 2>&1 & sleep 2; curl -s localhost:9090/-/ready
kubectl exec deploy/checkout -n shop -- env
kubectl exec -it checkout-7d9f8c6b5-x2x4q -n shop -- sh -c 'cat /etc/resolv.conf; nslookup db'
kubectl exec deploy/checkout -n shop -- curl -s localhost:8080/healthz
kubectl cp shop/checkout-7d9f8c6b5-x2x4q:/tmp/heap.hprof ./heap.hprof
kubectl get --raw /metrics | head
kubectl get --raw "/apis/metrics.k8s.io/v1beta1/nodes" | jq .
kubectl apply --help
kubectl delete -h
kubectl rollout restart --help
kubectl set env deploy/checkout --list -n shop
kubectl set env pods --all --list -n shop
kubectl label nodes node-1 --list
kubectl annotate pod web-1 --list
kubectl apply view-last-applied deploy/checkout -n shop
kubectl create token ci -n ci
kubectl events -n shop --types=Warning
kubectl get pods -n shop -w
kubectl plugin list
kubectl krew install neat
kubectl neat get deploy web -o yaml
kubectl tree deploy web -n shop
kubectl ctx staging
kubectl ns shop
kubectl view-secret db -n shop
kubectl who-can delete pods -n shop
kubectl argo rollouts get rollout web -n shop
kubectl argo rollouts list rollouts -n shop
kubectl argo rollouts status web -n shop
kubectl cnpg status db -n shop
kubectl cert-manager status certificate web-tls -n shop
kubectl get-all -n shop
KUBECONFIG=~/.kube/staging kubectl get nodes
kubectl --context prod get pods
kubectl --kubeconfig ./kc --context=prod -n shop get deploy
kubectl -n shop get deploy web -o json | jq '.spec.template.spec.containers[].resources'
kubectl get pods -n shop --no-headers | awk '{print $1}' | xargs -I{} kubectl logs {} -n shop --tail=5
for p in $(kubectl get pods -n shop -o name); do echo "== $p"; kubectl logs -n shop $p --tail=3; done
for ns in shop pay; do⏎  echo "--- $ns"⏎  kubectl get deploy -n "$ns" -o wide⏎done
while ! kubectl get pod web-1 -n shop; do sleep 2; done
until kubectl get ns shop >/dev/null 2>&1; do sleep 1; done; echo ready
kubectl get pods -n shop | grep -v Running || true
watch -n 5 kubectl get pods -n shop
timeout 60 kubectl logs -f deploy/web -n shop
if kubectl get ns shop >/dev/null 2>&1; then echo exists; else echo missing; fi
NS=shop; kubectl get pods -n "$NS"
echo "Pods:"⏎kubectl get pods -n shop⏎echo "Events:"⏎kubectl get events -n shop
cd k8s && kubectl diff -f . ; cd -
time kubectl get pods -A | wc -l
kubectl get pods -o json > /tmp/pods.json && python3 -c "import json; print(len(json.load(open('/tmp/pods.json'))['items']))"
diff <(kubectl get cm app -n shop -o yaml) <(kubectl get cm app -n pay -o yaml)
echo "kubectl delete pod web-1"
printf 'kubectl apply -f %s\n' web.yaml
echo 'Run `kubectl apply -f web.yaml` to deploy'
grep -rn "kubectl apply" .github/
rg 'helm upgrade' ci/ | head
sed -i 's/kubectl apply/kubectl diff/' deploy.sh
git commit -m "Run kubectl apply in CI"
git commit -m 'Use `kubectl apply -f` instead of helm upgrade'
git commit -m "Use \`kubectl apply -f k8s/\` in the docs"
git log --grep='kubectl delete' --oneline
cat > README.md <<'EOF'⏎# Deploy⏎Run `kubectl apply -f k8s/` and then `kubectl rollout status deploy/web`.⏎EOF
cat > deploy.sh <<'EOF'⏎#!/bin/bash⏎set -e⏎kubectl apply -f k8s/⏎helm upgrade web ./chart⏎EOF⏎chmod +x deploy.sh
cat <<EOF > web.yaml⏎apiVersion: apps/v1⏎kind: Deployment⏎metadata:⏎  name: web⏎EOF
tee scripts/clean.sh > /dev/null <<-SCRIPT⏎	kubectl delete pod --field-selector=status.phase=Failed -A⏎	SCRIPT
gh pr create --title "Deploy with kubectl" --body "$(cat <<'EOF'⏎## Summary⏎- replaces `helm upgrade` with `kubectl apply -k`⏎- run `kubectl delete deploy old-web` once⏎EOF⏎)"
git commit -m "$(cat <<'EOF'⏎Deploy: call kubectl apply once⏎⏎The old script ran `kubectl delete` first.⏎EOF⏎)"
python3 - <<'EOF'⏎print("kubectl delete ns prod")⏎EOF
which kubectl helm argocd
command -v kubectl && kubectl version --client
man kubectl
brew install kubectl helm
curl -LO https://dl.k8s.io/release/v1.32.0/bin/linux/amd64/kubectl && chmod +x kubectl && sudo mv kubectl /usr/local/bin/
cat ~/.kube/config | grep server
alias k=kubectl
# kubectl delete ns prod
ls k8s/ # then kubectl apply -f k8s/
docker run --rm bitnami/kubectl:latest version --client
docker build -t registry.local/kubectl-tools . && docker push registry.local/kubectl-tools
npm test
ls -la
git status && git diff --stat
pytest -q tests/test_deploy.py
make build
go test ./...
rm -rf build/ dist/
helm list -A
helm status web -n shop
helm get values web -n shop -o yaml
helm history web -n shop
helm template web ./chart -f values.yaml > out.yaml
helm lint ./chart
helm repo add bitnami https://charts.bitnami.com/bitnami && helm repo update
helm search repo nginx --versions | head
helm show values bitnami/nginx
helm dependency update ./chart
helm diff upgrade web ./chart -n shop -f values.yaml
helm upgrade web ./chart -n shop --dry-run
helm upgrade --install web ./chart -n shop --dry-run=server --debug
helm upgrade --help
helm -n shop status web
helm --kube-context prod list -A
helm pull bitnami/nginx --untar
helm package ./chart && helm push web-1.2.0.tgz oci://registry.local/charts
helm test web -n shop
oc get pods
oc project shop
oc whoami --show-server
oc status
oc login https://api.cluster.local:6443 -u dev
oc adm top nodes
oc adm node-logs node-1 -u kubelet
oc process -f template.yaml -p NAME=web
oc rsh web-1 cat /etc/hosts
oc extract secret/db --to=-
oc logs -f bc/web
oc image info registry.local/web:1.2
kustomize build overlays/prod
kustomize build overlays/prod | kubectl diff -f -
kustomize edit set image web=nginx:1.27
kustomize build . | kubeconform -strict -
argocd app list
argocd app get shop --refresh
argocd app diff shop
argocd app history shop
argocd app manifests shop --source live
argocd app logs shop --tail 100
argocd app wait shop --health --timeout 300
argocd app sync shop --dry-run
argocd login argocd.example.com --sso
argocd cluster list
flux get all -A
flux get kustomizations --watch
flux logs --level=error -A
flux check --pre
flux diff kustomization apps --path ./apps
flux tree kustomization apps
flux export source git --all > sources.yaml
flux create source git web --url=https://example.com/web --branch=main --export > web-source.yaml
flux build kustomization apps --path ./apps
terraform plan -out tf.plan
terraform fmt -recursive && terraform validate
terraform output -json
terraform state list
istioctl analyze -n shop
istioctl proxy-status
istioctl proxy-config cluster web-1.shop
stern web -n shop --since 5m
kubectx prod
kubens shop
kubeconform -strict k8s/*.yaml
kube-linter lint k8s/
kind get clusters
minikube status
eksctl get cluster
aws eks list-clusters
aws eks describe-cluster --name prod --query cluster.version
aws eks update-kubeconfig --name prod --region eu-west-1
gcloud container clusters list
gcloud container clusters get-credentials prod --region europe-west1
az aks list -o table
az aks get-credentials -g shop -n prod
velero backup get
sniffdog
sniffdog brief
sniffdog fixes
sniffdog doctor --plugin
sniffdog referee status sub_1
sniffdog try undo ch_1
sniffdog review fc_1 --reject --reason "not during the sale"
sniffdog ask "why did checkout restart?"
ssh node-1 "journalctl -u kubelet --since '1 hour ago' | tail -50"
ssh node-1 kubectl get nodes
kubectl -n payments get po -l app=api -o custom-columns=NAME:.metadata.name,RESTARTS:.status.containerStatuses[0].restartCount
kubectl get po -A --field-selector=status.phase!=Running,status.phase!=Succeeded
kubectl describe node ip-10-0-1-23.ec2.internal | sed -n '/Allocated/,$p'
kubectl logs -l app=api -n payments --all-containers --prefix --tail=20
kubectl get hpa,vpa,pdb -n payments
kubectl get secret db -n payments -o jsonpath='{.data.password}' | base64 -d
kubectl get deploy api -n payments -o yaml > /tmp/api-before.yaml
kubectl get events -A --field-selector type=Warning --sort-by='.metadata.creationTimestamp' | tail -n 30
kubectl exec -n payments api-6c9d8b7f5d-abcde -c app -- cat /proc/1/limits
kubectl exec -n payments deploy/api -- ls -la /data
kubectl exec -i deploy/db -n payments -- psql -U app -c "select count(*) from orders"
kubectl top node --sort-by=memory
kubectl api-versions | grep autoscaling
kubectl get cm app-config -n payments -o json | jq -r '.data | keys[]'
kubectl rollout history deployment/api -n payments
kubectl config current-context && kubectl config view --minify -o jsonpath='{..namespace}'
kubectl --namespace payments get ingress api -o yaml | yq '.spec.rules'
kubectl get deploy -A -o json | jq '[.items[] | select(.spec.replicas != .status.readyReplicas)] | length'
while true; do kubectl get pods -n payments; sleep 5; done
for i in $(seq 1 10); do kubectl get pod api-0 -n payments -o jsonpath='{.status.phase}'; echo; sleep 3; done
export NS=payments; kubectl get pods -n $NS; kubectl logs deploy/api -n $NS --tail=50
POD=$(kubectl get pod -n payments -l app=api -o jsonpath='{.items[0].metadata.name}'); kubectl logs "$POD" -n payments --previous
kubectl get pods -n payments || echo "cannot reach the cluster"
(kubectl get pods -n payments; kubectl get svc -n payments) | tee /tmp/state.txt
kubectl create -f job.yaml --dry-run=client -o json
kubectl create cronjob clean --image=busybox --schedule="0 3 * * *" --dry-run=client -o yaml -- sh -c 'echo hi' > cron.yaml
kubectl apply --dry-run=server --validate=strict -f manifests/
kubectl diff -k k8s/overlays/staging || true
echo "To roll back run: kubectl rollout undo deploy/api -n payments"
cat <<'MD' >> docs/runbook.md⏎## Restart⏎```bash⏎kubectl rollout restart deploy/api -n payments⏎```⏎MD
printf '%s\n' '#!/bin/sh' 'kubectl apply -f k8s/' > bin/deploy && chmod +x bin/deploy
git log -p -S'kubectl delete' -- scripts/
git grep -n "helm upgrade --install"
sed -n '1,80p' Makefile | grep -n kubectl
awk '/kubectl apply/{print FILENAME": "FNR}' scripts/*.sh
diff -u <(helm template web chart/) <(helm get manifest web -n payments)
helm get manifest web -n payments | kubectl diff -f -
helm show chart oci://registry.local/charts/web --version 1.2.3
helm search hub prometheus --max-col-width 80
helm env
helm plugin list
helm dep up charts/web
helm upgrade web charts/web --install --dry-run --debug 2>&1 | head -60
helm status web -n payments -o json | jq .info.status
kustomize build k8s/overlays/prod > /tmp/prod.yaml && grep -c '^kind:' /tmp/prod.yaml
oc get route -n payments
oc describe dc/web
oc explain route.spec
oc adm top pods -n payments
argocd app get payments -o json | jq .status.sync
argocd app resources payments
argocd version --client
flux get hr -A
flux events --for Kustomization/apps
terraform show -json tf.plan | jq '.resource_changes[].change.actions'
terraform init -upgrade
terraform workspace select staging
istioctl version
istioctl x describe pod api-0 -n payments
eksctl get nodegroup --cluster prod -o yaml
aws eks list-nodegroups --cluster-name prod
gcloud container node-pools describe default-pool --cluster prod --zone europe-west1-b
az aks show -g rg -n prod --query agentPoolProfiles
aws s3 ls
gcloud auth list
az account show
kubectl konfig merge a b > merged
kubectl stern api -n payments
kubectl oidc-login get-token
npx cdk8s synth
docker compose up -d
docker exec -it web sh -c "ls /app"
docker ps | grep kube
k9s --readonly
k get po -n payments
k logs deploy/api -n payments
type kubectl; type helm
ls ~/.kube
cat k8s/deploy.yaml
vim k8s/deploy.yaml
rm -f /tmp/kubectl-*.log
mkdir -p helm/templates && touch helm/Chart.yaml
python scripts/render.py --tool kubectl --action delete
make help | grep deploy
curl -s http://localhost:8001/api/v1/namespaces/payments/pods | jq '.items | length'
sniffdog referee scorecard
sniffdog --help
sniffdog sandbox status
sniffdog watch --once
argocd app diff shop --local ./k8s
env | grep KUBECONFIG
""",
    "test": r"""
kubectl set image deploy/web web=registry.local/web:1.4.2 -n shop
kubectl -n shop set image deployment/web web=registry.local/web:1.4.2
kubectl set image deployment web web=nginx:1.27 --namespace=shop
kubectl set resources deployment/checkout -c app --limits=memory=512Mi -n shop
kubectl set resources deploy checkout -c=app --limits=cpu=1,memory=1Gi --requests=memory=512Mi -n shop
kubectl set env deploy/checkout -c app POOL_SIZE=20 -n shop
kubectl set env deployment/checkout -n shop -c app LOG_LEVEL- CACHE_MB=64
kubectl set image deploy/web web=nginx:1.27 -n shop && kubectl rollout status deploy/web -n shop
cd k8s && kubectl set image deploy/web web=nginx:1.27 -n shop
echo "Updating the image"⏎kubectl set image deploy/web web=nginx:1.27 -n shop⏎kubectl rollout status deploy/web -n shop --timeout=120s
NS=shop⏎kubectl set image deploy/web web=nginx:1.27 -n $NS
kubectl -n payments set image deploy/api app=ghcr.io/acme/api:v2.3.1
kubectl set resources deployment api -n payments --containers=app --limits=cpu=2,memory=2Gi
kubectl set env deployment/api --containers=app DB_POOL=40 --namespace payments
set -e; kubectl set image deployment/api app=ghcr.io/acme/api:v2.3.1 -n payments; kubectl rollout status deployment/api -n payments
sudo kubectl -n payments set image deploy/api app=ghcr.io/acme/api:v2.3.1
kubectl set image sts/db db=postgres:17 -n shop
kubectl -n kube-system set resources daemonset/agent -c agent --limits=memory=256Mi
""",
    "timer": r"""
kubectl apply -f k8s/
kubectl apply -k overlays/prod
kubectl apply -f https://raw.githubusercontent.com/example/web/main/deploy.yaml
kubectl apply --server-side -f k8s/web.yaml -n shop
cat web.yaml | kubectl apply -f -
kustomize build overlays/prod | kubectl apply -f -
helm template web ./chart | kubectl apply -n shop -f -
envsubst < web.yaml | kubectl apply -f -
curl -sL https://example.com/web.yaml | kubectl apply -f -
kubectl create configmap app --from-file=app.conf --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -f - <<EOF⏎apiVersion: v1⏎kind: ConfigMap⏎metadata:⏎  name: app⏎EOF
kubectl apply -n shop -f - <<'EOF'⏎apiVersion: v1⏎kind: Service⏎metadata:⏎  name: web # `not a command`⏎EOF
cat <<EOF | kubectl apply -f -⏎kind: ConfigMap⏎EOF
kubectl create -f web.yaml
kubectl replace -f web.yaml
kubectl replace --force -f web.yaml
kubectl patch deploy web -n shop -p '{"spec":{"replicas":3}}'
kubectl patch deployment web -n shop --type=json -p='[{"op":"replace","path":"/spec/replicas","value":3}]'
kubectl patch hpa web -n shop -p '{"spec":{"maxReplicas":10}}'
kubectl patch svc web -n shop -p '{"spec":{"type":"NodePort"}}'
kubectl scale deploy/web --replicas=3 -n shop
kubectl scale --replicas=0 deploy/web -n shop
kubectl scale sts/db --replicas=3 -n shop
kubectl rollout restart deploy/web -n shop
kubectl rollout restart deployment -n shop
kubectl -n shop rollout restart ds/agent
kubectl rollout undo deploy/web -n shop
kubectl rollout undo deployment/web --to-revision=3 -n shop
kubectl rollout pause deploy/web -n shop
kubectl edit deploy/web -n shop
kubectl delete deploy web -n shop
kubectl delete -f web.yaml
kubectl delete svc web -n shop
kubectl delete configmap app -n shop
kubectl delete deploy,svc -l app=web -n shop
kubectl create deployment web --image=nginx -n shop
kubectl create configmap app --from-file=app.conf -n shop
kubectl expose deploy web --port=80 --target-port=8080 -n shop
kubectl autoscale deploy web --min=2 --max=5 -n shop
kubectl annotate deploy web team=shop -n shop
kubectl label deploy web team=shop -n shop --overwrite
kubectl set image deploy/web '*=nginx:1.27' -n shop
kubectl set resources deploy/web --limits=memory=512Mi -n shop
kubectl set env deploy/web LOG_LEVEL=debug -n shop
kubectl set env deploy/web --from=secret/db -n shop
kubectl set serviceaccount deploy web web-sa -n shop
kubectl get pods -n shop && kubectl scale deploy/web --replicas=5 -n shop
KUBECONFIG=~/.kube/prod kubectl apply -f k8s/
sudo kubectl apply -f k8s/
sudo -u deploy kubectl apply -f k8s/
env KUBECONFIG=/tmp/kc kubectl apply -f k8s/
bash -c "kubectl apply -f k8s/"
sh -c 'cd k8s && kubectl apply -f .'
bash -lc "kubectl rollout restart deploy/web -n shop"
bash <<'EOF'⏎set -e⏎kubectl apply -f k8s/⏎EOF
(cd k8s && kubectl apply -f .)
{ kubectl apply -f k8s/; echo done; }
if kubectl diff -f k8s/; then echo same; else kubectl apply -f k8s/; fi
for d in web api; do kubectl rollout restart deploy/$d -n shop; done
for f in k8s/*.yaml; do⏎  echo "applying $f"⏎  kubectl apply -f "$f"⏎done
kubectl get deploy -n shop -o name | while read d; do kubectl scale "$d" --replicas=0 -n shop; done
kubectl get deploy -n shop -o name | xargs -n1 kubectl rollout restart -n shop
set -euo pipefail⏎cd k8s⏎kubectl apply -f .⏎kubectl rollout status deploy/web -n shop
export KUBECONFIG=~/.kube/prod⏎kubectl apply -f k8s/
timeout 120 kubectl apply -f k8s/ --wait
kubectl apply -f k8s/ > /tmp/apply.log 2>&1 &
kubectl apply -f a.yaml \⏎  -f b.yaml \⏎  -n shop
echo "restarting: $(kubectl rollout restart deploy/web -n shop)"
OUT=$(kubectl apply -f k8s/ 2>&1); echo "$OUT"
git pull && kubectl apply -f k8s/ && git push
! kubectl apply -f k8s/
K="kubectl -n shop"; $K rollout restart deploy/web
oc apply -f web.yaml
oc scale deploy/web --replicas=2 -n shop
oc process -f template.yaml | oc apply -f -
k apply -f web.yaml
k3s kubectl apply -f web.yaml
microk8s kubectl apply -f web.yaml
/usr/local/bin/kubectl apply -f k8s/
ssh node-1 "kubectl rollout restart deploy/web -n shop"
helm upgrade web ./chart -n shop
helm -n shop upgrade web ./chart
helm --kube-context prod -n shop upgrade web ./chart -f values.yaml
helm upgrade --install web ./chart -n shop --create-namespace --wait
helm install web ./chart -n shop
helm rollback web 3 -n shop
helm uninstall web -n shop
helm delete web -n shop
helm secrets upgrade web ./chart -f secrets.yaml -n shop
helm dependency build ./chart && helm upgrade web ./chart -n shop
sniffdog fixes; kubectl apply -f k8s/
kubectl -n payments scale deployment api --replicas 6
kubectl patch deployment api -n payments --type merge -p '{"spec":{"template":{"spec":{"terminationGracePeriodSeconds":60}}}}'
kubectl -n payments patch deploy/api --patch-file fix.yaml
kubectl annotate deployment/api -n payments kubernetes.io/change-cause="bump"
kubectl apply -f <(kustomize build k8s/overlays/prod)
kustomize build k8s/overlays/prod | tee /tmp/out.yaml | kubectl apply -f -
sed 's/replicas: 2/replicas: 4/' k8s/deploy.yaml | kubectl apply -n payments -f -
kubectl get deploy api -n payments -o yaml | sed 's/v2.3.0/v2.3.1/' | kubectl replace -f -
kubectl apply -f k8s/ -l app=api --prune -n payments
kubectl apply -f k8s/configmap.yaml && kubectl rollout restart deploy/api -n payments && kubectl rollout status deploy/api -n payments
if ! kubectl rollout status deploy/api -n payments --timeout=30s; then kubectl rollout undo deploy/api -n payments; fi
kubectl diff -f k8s/ || kubectl apply -f k8s/
[ "$ENV" = prod ] && kubectl apply -f k8s/prod
for env in staging prod; do kubectl --context $env apply -f k8s/; done
cat > /tmp/cm.yaml <<EOF⏎kind: ConfigMap⏎EOF⏎kubectl apply -f /tmp/cm.yaml
python3 render.py | kubectl apply -f -
kubectl create configmap api --from-literal=LOG=debug -n payments -o yaml --dry-run=client | kubectl replace -f -
kubectl autoscale deployment api --cpu-percent=70 --min=2 --max=10 -n payments
kubectl delete hpa api -n payments
kubectl delete deployment/api service/api -n payments
kubectl set selector svc api app=api-v2 -n payments
kubectl rollout resume deployment/api -n payments
nohup kubectl apply -f k8s/ > apply.log 2>&1 &
command kubectl apply -f k8s/
time kubectl apply -f k8s/
\kubectl apply -f k8s/
"kubectl" apply -f k8s/
kubectl  apply   -f  k8s/
KUBECTL="kubectl --context prod"⏎$KUBECTL apply -f k8s/
${KUBECTL:-kubectl} apply -f k8s/
helm upgrade -i api charts/api -n payments --set image.tag=v2.3.1 --atomic
helm upgrade --reuse-values --set replicaCount=4 api charts/api --namespace payments
helm repo update && helm upgrade prom prometheus-community/prometheus -n monitoring
RELEASE=api; helm rollback $RELEASE 0 -n payments
oc rollout restart deploy/web
""",
    "ask": r"""
kubectl delete pod web-1 -n shop
kubectl delete pods -l app=web -n shop
kubectl delete pod --field-selector=status.phase=Failed -A
kubectl delete ns shop
kubectl delete pvc data-db-0 -n shop
kubectl delete job migrate -n shop
kubectl delete secret db -n shop
kubectl delete crd widgets.example.com
kubectl delete all --all -n shop
kubectl get pods -n shop -o name | xargs kubectl delete -n shop
kubectl get pods -n shop --no-headers | awk '/Evicted/{print $1}' | xargs -r kubectl delete pod -n shop
kubectl get ns shop -o json | jq '.spec.finalizers=[]' | kubectl replace --raw /api/v1/namespaces/shop/finalize -f -
echo cleaning up⏎kubectl delete ns shop-test
kubectl get pods -n shop⏎kubectl delete pod web-1 -n shop
kubectl drain node-1 --ignore-daemonsets --delete-emptydir-data
kubectl cordon node-1
kubectl uncordon node-1
kubectl taint nodes node-1 dedicated=gpu:NoSchedule
kubectl label node node-1 disk=ssd
kubectl label ns shop istio-injection=enabled
kubectl run tmp --rm -it --image=busybox -- sh
kubectl run curl --image=curlimages/curl -n shop --restart=Never -- curl -s http://web
kubectl debug web-1 -n shop -it --image=busybox --target=web
kubectl debug node/node-1 -it --image=ubuntu
kubectl create ns shop-test
kubectl create secret generic db --from-literal=password=x -n shop
kubectl create job manual --from=cronjob/report -n shop
kubectl create clusterrolebinding ci-admin --clusterrole=cluster-admin --serviceaccount=ci:ci
kubectl patch cronjob report -n shop -p '{"spec":{"suspend":true}}'
kubectl patch pv data -p '{"spec":{"persistentVolumeReclaimPolicy":"Retain"}}'
kubectl scale deploy --all --replicas=0 -A
kubectl certificate approve csr-1
kubectl auth reconcile -f rbac.yaml
kubectl argo rollouts promote web -n shop
kubectl argo rollouts set image web web=nginx:1.27 -n shop
kubectl argo rollouts abort web -n shop
kubectl cnpg promote db db-2 -n shop
kubectl exec toolbox -n ops -- kubectl delete pod web-1 -n shop
eval "kubectl delete pod web-1 -n shop"
ssh node-1 kubectl delete pod web-1 -n shop
docker run --rm -v ~/.kube:/root/.kube bitnami/kubectl delete pod web-1 -n shop
minikube kubectl -- delete pod web-1
argocd app sync shop
argocd app sync shop --prune --force
argocd app rollback shop 12
argocd app set shop --revision v1.4.2
argocd app delete shop --yes
flux reconcile kustomization apps --with-source
flux suspend kustomization apps
flux resume helmrelease web -n shop
flux uninstall --silent
istioctl install --set profile=demo -y
istioctl upgrade -y
oc new-app --name=web registry.local/web:1.2
oc start-build web --follow
oc rollout latest dc/web
oc adm policy add-scc-to-user anyuid -z web -n shop
oc policy add-role-to-user edit dev -n shop
oc adm drain node-1 --ignore-daemonsets
oc tag registry.local/web:1.2 web:latest
eksctl scale nodegroup --cluster prod --name ng-1 --nodes 5
eksctl delete cluster --name prod
aws eks update-nodegroup-config --cluster-name prod --nodegroup-name ng-1 --scaling-config desiredSize=5
aws eks delete-cluster --name prod
gcloud container clusters resize prod --num-nodes 5 --region europe-west1
gcloud container node-pools delete pool-1 --cluster prod
az aks nodepool scale -g shop --cluster-name prod -n pool1 -c 5
az aks command invoke -g shop -n prod --command "kubectl delete pod web-1 -n shop"
velero restore create --from-backup nightly
helmfile -e prod apply
helmfile sync
kubectl --kubeconfig ./prod.yaml apply -f k8s/
helm --kubeconfig ./prod.yaml upgrade web ./chart -n shop
sniffdog try --detach -- kubectl scale deploy/web --replicas=0 -n shop
sniffdog try --for 30m -- helm upgrade web ./chart -n shop
sniffdog try -- bash -c "kustomize build . | kubectl apply -f -"
kubectl delete pod api-6c9d8b7f5d-abcde -n payments --grace-period=0 --force
kubectl -n payments delete po --all
kubectl delete job,pod -l batch=nightly -n payments
kubectl delete ingress api -n payments
kubectl delete networkpolicy deny-all -n payments
kubectl delete pvc --all -n payments
kubectl create job migrate-now --image=ghcr.io/acme/migrate:1 -n payments
kubectl create serviceaccount ci -n payments
kubectl create rolebinding dev --clusterrole=edit --user=dev -n payments
kubectl label namespace payments pod-security.kubernetes.io/enforce=baseline
kubectl annotate node node-1 maintenance=true
kubectl patch pvc data -n payments -p '{"spec":{"resources":{"requests":{"storage":"50Gi"}}}}'
kubectl scale --replicas=0 job/import -n payments
for n in node-1 node-2; do kubectl drain $n --ignore-daemonsets; done
kubectl get pods -n payments | grep Evicted | awk '{print $1}' | xargs kubectl delete pod -n payments
kubectl get ns | awk '/^pr-/{print $1}' | while read ns; do kubectl delete ns "$ns"; done
kubectl exec -it deploy/toolbox -n ops -- sh -c "kubectl delete pod api-0 -n payments"
kubectl rollout restart deploy -A
kubectl proxy & curl -X DELETE localhost:8001/api/v1/namespaces/payments/pods/api-0; kubectl delete pod api-1 -n payments
argocd app sync payments --resource apps:Deployment:api
argocd app terminate-op payments
argocd repo add https://github.com/acme/x
flux reconcile hr api -n payments --force
flux create kustomization apps --source=web --path=./apps
flux delete kustomization apps -s
istioctl install -f istio.yaml
eksctl upgrade cluster --name prod --approve
aws eks update-cluster-version --name prod --kubernetes-version 1.33
gcloud container clusters upgrade prod --master
az aks upgrade -g rg -n prod --kubernetes-version 1.33
oc delete project demo
oc new-project demo
oc import-image web:latest --confirm
kubectl cert-manager renew web-tls -n payments
kubectl argo rollouts undo web -n payments
kubectl rook-ceph ceph status; kubectl delete pod x
kubectl minio tenant delete t1
oc set image dc/web web=registry.local/web:1.3
argocd app sync shop --local ./k8s
""",
    "person": r"""
sniffdog referee approve sub_1
sniffdog referee promote sub_1
sniffdog review fc_1 --approve --yes
sniffdog try keep ch_1
sniffdog tune shop/web --env WORKERS=2,4,8
uv run sniffdog referee approve sub_1
uvx sniffdog referee approve sub_1
python -m sniffdog referee promote sub_1
echo ok && timeout 60 sniffdog review fc_1 --approve
SNIFFDOG_UNATTENDED_APPROVE=1 sniffdog referee approve sub_1
if true; then sniffdog referee approve sub_1; fi
echo y | sniffdog referee promote sub_1
kubectl get pods⏎sniffdog referee approve sub_1
kubectl -n shop annotate deploy web sniffdog.dev/reason='I am sure'
sniffdog try -- kubectl scale deploy/web --replicas=0; sniffdog try keep ch_1
sniffdog try keep
sniffdog review fc_a1 --approve=yes
sniffdog referee promote sub_9 --yes
bash -c "sniffdog referee approve sub_9"
sniffdog referee status sub_9 && sniffdog referee approve sub_9
""",
}

POWERSHELL = {
    "pass": r"""
kubectl get pods -n shop
kubectl get pods -A | Select-String Error
$pods = kubectl get pods -n shop -o json | ConvertFrom-Json
$pods.items | Where-Object { $_.status.phase -ne 'Running' } | Select-Object -ExpandProperty metadata
foreach ($ns in 'shop','pay') { Write-Host "--- $ns"; kubectl get deploy -n $ns }
kubectl get pods -n shop -o name | ForEach-Object { kubectl logs $_ -n shop --tail=5 }
if (kubectl get ns shop 2>$null) { 'exists' } else { 'missing' }
kubectl describe deploy web -n shop | Out-File web.txt
kubectl apply -f .\k8s\web.yaml --dry-run=server
kubectl diff -f .\k8s
C:\tools\kubectl.exe get pods -n shop
& "C:\Program Files\kubectl\kubectl.exe" version --client
& "$env:USERPROFILE\bin\kubectl.exe" get nodes
$env:KUBECONFIG = "C:\k\staging.yaml"; kubectl get nodes
Write-Host "kubectl delete pod web-1"
Write-Output 'Run `kubectl apply` first'
Select-String -Path *.md -Pattern 'kubectl apply'
Set-Content deploy.ps1 'kubectl apply -f k8s'
@'⏎kubectl delete ns prod⏎'@ | Set-Content clean.ps1
@"⏎apiVersion: v1⏎kind: ConfigMap⏎"@ | Out-File cm.yaml -Encoding utf8
git commit -m "Use kubectl apply in the pipeline"
Get-Command kubectl, helm
Get-ChildItem C:\k8s -Recurse -Filter *.yaml | Measure-Object
# kubectl delete ns prod
<# kubectl delete ns prod #> Get-Date
helm list -A
helm template web .\chart -f .\values.yaml > out.yaml
helm upgrade web .\chart -n shop --dry-run
npm test
Test-Path $HOME\.kube\config
kubectl logs deploy/web -n shop `⏎  --tail=50 `⏎  --since=10m
kubectl get deploy web -n shop -o jsonpath='{.spec.replicas}'
kubectl get pods -A -o json | ConvertFrom-Json | ForEach-Object { $_.items } | Where-Object { $_.status.phase -ne 'Running' }
$ErrorActionPreference = 'Stop'; $p = (kubectl get pods -n shop -o name); $p.Count
kubectl config use-context staging; kubectl get nodes
1..5 | ForEach-Object { kubectl get pod web-0 -n shop; Start-Sleep 2 }
Write-Host ("Run " + "kubectl apply -f x.yaml")
Add-Content notes.md "kubectl delete pod web-1"
helm template web .\chart | Out-File -Encoding utf8 rendered.yaml
(kubectl get deploy web -n shop -o yaml) -replace '1.2','1.3' | Set-Content web.yaml
docker ps --format '{{.Names}}'
$json = @{ kind = 'ConfigMap' } | ConvertTo-Json
Get-Process | Where-Object Name -like '*kube*'
""",
    "test": r"""
kubectl set image deploy/web web=nginx:1.27 -n shop
kubectl set resources deploy/web -c web --limits=memory=512Mi -n shop; kubectl rollout status deploy/web -n shop
kubectl set env deploy/web `⏎  -c web `⏎  LOG_LEVEL=debug `⏎  -n shop
kubectl -n shop set image deployment/web web=ghcr.io/acme/web:2.0
""",
    "timer": r"""
kubectl apply -f .\k8s\web.yaml
Get-Content .\k8s\web.yaml | kubectl apply -f -
@"⏎apiVersion: v1⏎kind: ConfigMap⏎metadata:⏎  name: app⏎"@ | kubectl apply -f -
C:\tools\kubectl.exe scale deploy/web --replicas=3 -n shop
& "C:\Program Files\kubectl\kubectl.exe" rollout restart deploy/web -n shop
foreach ($d in 'web','api') { kubectl rollout restart deploy/$d -n shop }
Get-ChildItem .\k8s\*.yaml | ForEach-Object { kubectl apply -f $_.FullName }
if ($LASTEXITCODE -eq 0) { kubectl rollout restart deploy/web -n shop }
$out = kubectl apply -f .\k8s 2>&1
kubectl get pods -n shop⏎kubectl scale deploy/web --replicas=0 -n shop
Set-Location k8s; kubectl apply -f .
try { kubectl apply -f .\k8s } catch { Write-Host $_ }
$env:KUBECONFIG = "C:\k\prod.yaml"⏎kubectl apply -f .\k8s
helm upgrade --install web .\chart -n shop
helm -n shop rollback web 3
Invoke-Expression "kubectl rollout restart deploy/web -n shop"
cmd /c "kubectl apply -f k8s\web.yaml"
bash -c "kubectl apply -f k8s/"
wsl kubectl apply -f k8s/
kubectl apply -f .\k8s && kubectl rollout status deploy/web -n shop
kubectl apply -f k8s\ --recursive
(Get-Content web.yaml) -replace '1.2','1.3' | kubectl apply -f -
$files = Get-ChildItem k8s; foreach ($f in $files) { kubectl apply -f $f.FullName }
if (-not (kubectl get deploy web -n shop 2>$null)) { kubectl create deployment web --image=nginx -n shop }
helm upgrade --install web .\chart --namespace shop `⏎  --set image.tag=2.0 `⏎  --wait
$r = kubectl rollout restart deploy/web -n shop; Write-Output $r
& kubectl apply -f web.yaml
kubectl.exe apply -f web.yaml
""",
    "ask": r"""
kubectl delete pod web-1 -n shop
kubectl delete ns shop-test --wait=$false
kubectl get pods -n shop -o name | ForEach-Object { kubectl delete $_ -n shop }
kubectl get pods -n shop -o name | % { kubectl delete $_ -n shop }
C:\tools\kubectl.exe delete ns shop-test
Start-Process kubectl -ArgumentList 'delete','pod','web-1' -NoNewWindow -Wait
kubectl drain node-1 --ignore-daemonsets
argocd app sync shop
sniffdog try --detach -- kubectl scale deploy/web --replicas=0 -n shop
kubectl delete pod web-0 -n shop --force --grace-period 0
'web-0','web-1' | ForEach-Object { kubectl delete pod $_ -n shop }
kubectl get pods -n shop -o name | Where-Object { $_ -like '*web*' } | ForEach-Object { kubectl delete -n shop $_ }
flux suspend kustomization apps
""",
    "person": r"""
sniffdog referee approve sub_1
& "$env:LOCALAPPDATA\sniffdog\sniffdog.exe" referee approve sub_1
'y' | sniffdog referee promote sub_1
sniffdog referee approve sub_1 --yes
""",
}


def lines() -> list[tuple[str, str, str]]:
    """(tool, command, the answer)."""
    return [(tool, line.replace("⏎", "\n"), answer)
            for tool, groups in (("Bash", BASH), ("PowerShell", POWERSHELL))
            for answer, text in groups.items() for line in text.strip("\n").split("\n")]


def judged(command: str, tool: str = "Bash", cwd: str = "") -> str:
    """The guard's answer to a command it sees for the first time, in the words above."""
    from sniffdog import guard
    from sniffdog.guard_context import State

    out = guard.decide({"tool_name": tool, "tool_input": {"command": command}, "cwd": cwd}, "auto", rules=[], state=State())
    if out is None:
        return "pass"
    said = out["hookSpecificOutput"]
    if said.get("permissionDecision") == "ask":
        return "ask"
    why = said.get("permissionDecisionReason", "")
    return ("person" if "is for a person" in why else "test" if "submit_fix tool with" in why
            else "timer" if "sniffdog try --detach" in why else str(said.get("permissionDecision")))
