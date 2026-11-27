# Docker memory limits for Factory gates

A gate can invoke Docker directly or indirectly from a shell, package script or test harness.
Set limits at the command or container definition that owns the workload. Factory leaves
profile commands intact. Its 10 GiB ceiling is shared by the processes in the systemd user
slice, including the Docker client. Host consumption also includes the daemon, build
executors, test containers and other services that run in separate cgroups.

## Build limits

| Builder | Limit available | Scope |
| --- | --- | --- |
| Legacy `docker build` | `--memory`, `--memory-swap` and `--cgroup-parent` | Intermediate build containers. Docker marks this builder deprecated. [Legacy CLI](https://docs.docker.com/reference/cli/docker/image/build/) |
| BuildKit with the `docker` driver | `--resource memory=…` and `--resource memory-swap=…` with a compatible Linux backend. `--cgroup-parent` sets the parent for `RUN` instructions. | Each `RUN` step independently. Parallel steps and builds add up. The integrated BuildKit server shares the daemon's cgroup. [Buildx CLI](https://docs.docker.com/reference/cli/docker/buildx/build/), [Docker driver](https://docs.docker.com/build/builders/drivers/docker/) |
| BuildKit with the `docker-container` driver | A named builder with `--driver-opt memory=…` and `--driver-opt memory-swap=…`. Use `--load` when the gate needs the image in the local store. | The builder container and processes accounted under it share the cap, including concurrent jobs on that builder. Verify that its workers are descendants. Each additional builder has its own cap. Docker documents the driver's `cgroup-parent` option for the `cgroupfs` driver. [Container driver](https://docs.docker.com/build/builders/drivers/docker-container/) |

`memory-swap` is the total for RAM plus swap. Set it equal to `memory` to disallow swap
for that container or build step. Where supported, a dedicated BuildKit config with
`max-parallelism` can reduce concurrent steps. Budget separately for multiple builds, the
Docker daemon, and unrelated containers. [Docker memory flags](https://docs.docker.com/engine/containers/resource_constraints/),
[BuildKit parallelism](https://docs.docker.com/build/buildkit/configure/#max-parallelism)

## Applying limits to a project

A frontend gate might run `docker build -t example/frontend:check .` from the frontend checkout.
On a host with compatible BuildKit support, add per-step limits while keeping the image tag and
build context. Treat 4 GiB as a starting point to validate against the project's build and maximum
parallelism.

```sh
heavy docker build --resource memory=4g --resource memory-swap=4g -t example/frontend:check .
```

Within a protected Factory gate, the Docker command can use those flags directly because the
runner already belongs to the slice. Confirm support in `docker build --help` and measure
`memory.max` in a small uncached `RUN` step before relying on the limits. Docker may reuse
cached steps without executing them. For identical steps requested concurrently with
different limits, BuildKit uses the loosest limits.
[Buildx per-step limits](https://docs.docker.com/reference/cli/docker/buildx/build/#set-cpu-and-memory-limits-for-build-containers---resource)

For Compose test services, set `mem_limit` and `memswap_limit` on each service. For Node
Testcontainers, apply `.withResourcesQuota({ memory: … })` at the container builders,
including shared PostgreSQL and NATS helpers where used. Audit every concurrently started
container and set explicit swap limits through the Docker create configuration if needed.
For example, a load test can set a PostgreSQL quota of 2 GB in budget mode and 0.5 GB
in the ordinary run. A shared E2E harness that starts PostgreSQL and NATS concurrently needs
limits at those container definitions too. Review integration tests that start PostgreSQL
directly and budget for the Testcontainers reaper. A project's budget setting activates the
checks and quotas implemented by that project's tests.
[Compose container settings](https://docs.docker.com/reference/compose-file/container-spec/),
[Testcontainers resource quota](https://node.testcontainers.org/features/containers/#with-resources-quota)

To enforce one aggregate host budget, arrange for the local workload, a dedicated Docker
and BuildKit runtime, its build executors and its test containers to share a capped ancestor.
Host operators need to verify the actual parent cgroups, including the daemon and containerd,
and account for processes outside that ancestor. On a rootful Docker host with the systemd
driver, Docker's container `cgroup-parent` names a system slice. Passing the user slice's
name to this daemon does not join the existing user-manager cgroup. This requires host
setup and a rollout independent of the Factory gate runner.
[Docker cgroup parents](https://docs.docker.com/reference/cli/dockerd/#default-cgroup-parent)
