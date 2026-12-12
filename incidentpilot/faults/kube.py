"""A small wrapper around the kubectl CLI.

Why kubectl and not the Python client: the fault engine runs with *your*
admin kubeconfig, every command it runs is one you could type yourself (and
did, in the Phase 0 drills), and `--v` debugging works as usual. The agents
never use this; they get read-only tools under their own service account in
Phase 3.
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any, Callable


class KubectlError(RuntimeError):
    pass


class Kubectl:
    def __init__(
        self,
        context: str | None = None,
        namespace: str = "boutique",
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        verbose: bool = False,
    ):
        self.context = context or os.environ.get("KUBE_CONTEXT", "kind-incidentpilot")
        self.namespace = namespace
        self._runner = runner
        self.verbose = verbose

    def run(self, *args: str, input: str | None = None, timeout: float = 120, check: bool = True) -> str:
        cmd = ["kubectl", "--context", self.context, "-n", self.namespace, *args]
        if self.verbose:
            print("  $", " ".join(cmd))
        try:
            proc = self._runner(cmd, input=input, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise KubectlError(f"timed out after {timeout}s: {' '.join(cmd)}") from exc
        if check and proc.returncode != 0:
            raise KubectlError(f"{' '.join(args[:3])} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc.stdout

    # --- reads ---
    def get_json(self, kind: str, name: str) -> dict[str, Any]:
        return json.loads(self.run("get", kind, name, "-o", "json"))

    def names(self, kinds: str, selector: str | None = None) -> list[str]:
        args = ["get", kinds, "-o", "name", "--ignore-not-found"]
        if selector:
            args += ["-l", selector]
        return [line for line in self.run(*args).splitlines() if line.strip()]

    def deployment_states(self) -> dict[str, tuple[int, int]]:
        """name -> (generation, desired replicas). Used to prove agents changed nothing."""
        items = json.loads(self.run("get", "deployments", "-o", "json"))["items"]
        return {d["metadata"]["name"]: (d["metadata"].get("generation", 0), d["spec"].get("replicas", 1))
                for d in items}

    # --- writes (fault injection and cleanup only) ---
    def apply(self, manifest: dict[str, Any]) -> None:
        self.run("apply", "-f", "-", input=json.dumps(manifest))

    def delete(self, kind: str, name: str) -> None:
        self.run("delete", kind, name, "--ignore-not-found", "--wait=false")

    def patch_json(self, kind: str, name: str, ops: list[dict[str, Any]]) -> None:
        self.run("patch", kind, name, "--type=json", "-p", json.dumps(ops))

    def set_env(self, deployment: str, container: str, env: dict[str, str]) -> None:
        self.run("set", "env", f"deployment/{deployment}", "-c", container,
                 *[f"{k}={v}" for k, v in env.items()])

    def set_image(self, deployment: str, container: str, image: str) -> None:
        self.run("set", "image", f"deployment/{deployment}", f"{container}={image}")

    def scale(self, deployment: str, replicas: int) -> None:
        self.run("scale", f"deployment/{deployment}", f"--replicas={replicas}")

    def exec(self, deployment: str, container: str, command: list[str], timeout: float = 30) -> str:
        return self.run("exec", f"deployment/{deployment}", "-c", container, "--", *command, timeout=timeout)

    def delete_pods(self, selector: str) -> None:
        self.run("delete", "pods", "-l", selector, "--wait=false")

    def rollout_status(self, deployment: str, timeout_s: int = 300) -> None:
        self.run("rollout", "status", f"deployment/{deployment}", f"--timeout={timeout_s}s",
                 timeout=timeout_s + 10)
