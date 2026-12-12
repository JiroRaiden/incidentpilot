# Phase 0 — Setup and Kubernetes basics

Goal for this week: you can create a cluster, deploy a toy app, break it on
purpose, and find out *why* it broke using only `kubectl`. Every drill below
maps to a fault category you will automate in Phase 2, so this is practice for
the fault library and for the cluster specialist agent.

## 1. Windows: WSL2 with a memory cap

Skip to step 2 on Linux or macOS.

1. In PowerShell (as admin): `wsl --install -d Ubuntu-24.04`, then reboot.
2. Create `C:\Users\<you>\.wslconfig`:

   ```ini
   [wsl2]
   memory=10GB      # leave ~6 GB for Windows; the full stack needs about 6-7 GB
   processors=6
   swap=4GB
   ```

3. `wsl --shutdown` in PowerShell, then reopen Ubuntu. Check with `free -g`.

Keep the repo **inside** WSL (e.g. `~/code/incidentpilot`), not under `/mnt/c`.
File access across the Windows boundary is many times slower.

## 2. Docker

Either Docker Desktop with the WSL2 backend, or Docker Engine inside WSL (lighter):

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER     # then close and reopen the terminal
docker run --rm hello-world
```

If `docker` says the daemon isn't running, check that systemd is on:
`/etc/wsl.conf` should contain `[boot]` / `systemd=true`.

## 3. kind, kubectl, Helm

```bash
# kind (check https://kind.sigs.k8s.io/docs/user/quick-start/ for newer versions)
curl -Lo ./kind https://kind.sigs.k8s.io/dl/v0.33.0/kind-linux-amd64
chmod +x kind && sudo mv kind /usr/local/bin/

# kubectl (latest stable)
curl -LO "https://dl.k8s.io/release/$(curl -Ls https://dl.k8s.io/release/stable.txt)/bin/linux/amd64/kubectl"
sudo install -m 0755 kubectl /usr/local/bin/kubectl && rm kubectl

# Helm
curl -fsSL https://raw.githubusercontent.com/helm/helm/main/scripts/get-helm-3 | bash
```

## 4. Raise inotify limits (prevents "too many open files")

kind runs every pod's containers inside one Docker container, and log tailing
and the kubelet use a lot of inotify watches. Ubuntu's defaults (8192/128) are
too low. This is kind's own documented fix:

```bash
sudo tee /etc/sysctl.d/99-kind.conf <<'EOF'
fs.inotify.max_user_watches = 524288
fs.inotify.max_user_instances = 512
EOF
sudo sysctl --system
```

## 5. Python and the Gemini smoke test

```bash
cd incidentpilot
make venv                      # creates .venv with the project + dev tools
cp .env.example .env           # then paste your key from aistudio.google.com/apikey
make gemini-smoke
```

You should see the model call `get_pod_status` for each service, then name
paymentservice as unhealthy because it was OOMKilled. Read
`scripts/gemini_smoke.py`: the loop in `run()` is what every agent repeats.

`make prereqs` checks steps 2–4 for you.

Before your first `make cluster`, two offline checks (no cluster needed):

```bash
make validate   # every manifest, chaos object and Helm values file against official schemas
make sim        # every CLI end to end against a simulated cluster, ~30 s
```

If both pass, anything that breaks in `make cluster` is about your machine or the
real charts, not a typo in the repo.

## 6. Drills on a toy app

Use a throwaway cluster so mistakes don't touch the real one:

```bash
kind create cluster --name toy
kubectl create namespace toy
kubectl config set-context --current --namespace toy
```

**Deploy and inspect**

```bash
kubectl create deployment web --image=nginx:1.27 --replicas=2
kubectl expose deployment web --port 80
kubectl get pods -o wide
kubectl describe deployment web
kubectl logs deploy/web
kubectl port-forward svc/web 8081:80     # open http://localhost:8081, Ctrl-C to stop
```

**Drill A: wrong image tag** (fault category: config/deploy)

```bash
kubectl set image deployment/web nginx=nginx:does-not-exist
kubectl get pods                         # ErrImagePull / ImagePullBackOff
kubectl get events --sort-by=.lastTimestamp | tail
kubectl rollout history deployment/web
kubectl rollout undo deployment/web      # this is the executor's "rollback" action
```

Notice: the old pods kept serving during the bad rollout. A rolling update
won't remove healthy pods until new ones are ready.

**Drill B: out of memory** (fault category: pod/process)

```bash
kubectl run hog --image=polinux/stress --restart=Never \
  --overrides='{"spec":{"containers":[{"name":"hog","image":"polinux/stress",
  "command":["stress","--vm","1","--vm-bytes","200M","--vm-hang","1"],
  "resources":{"limits":{"memory":"64Mi"}}}]}}'
kubectl get pod hog                      # OOMKilled
kubectl get pod hog -o jsonpath='{.status.containerStatuses[0].state.terminated.reason}'
```

**Drill C: crash loop** (fault category: pod/process)

```bash
kubectl create deployment crasher --image=busybox -- sh -c 'echo starting; exit 1'
kubectl get pods -w                      # CrashLoopBackOff, restart count climbing
kubectl logs deploy/crasher --previous   # logs of the crashed container
```

**Drill D: broken readiness probe** (fault category: config/deploy)

```bash
kubectl patch deployment web --type=json -p='[{"op":"add",
  "path":"/spec/template/spec/containers/0/readinessProbe",
  "value":{"httpGet":{"path":"/nope","port":80},"periodSeconds":2}}]'
kubectl get pods                         # Running but 0/1 READY
kubectl get endpointslices -l kubernetes.io/service-name=web   # no ready endpoints
```

The pod is "Running" but receives no traffic. That gap between status and
reality is exactly what the agents must learn to spot.

**Clean up:** `kind delete cluster --name toy`

**Exit check:** for each drill you can say which command showed the cause
first. Write that down; it becomes the cluster specialist's prompt.
