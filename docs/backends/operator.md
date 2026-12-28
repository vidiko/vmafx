# vmafx-operator container image

The vmafx-operator is the Kubernetes operator binary that reconciles the
`VmafxJob`, `VmafxNode`, and `VmafxModelTraining` custom resource definitions
(CRDs). It is published as a signed, SBOM-attested OCI image on every release tag.

ADR reference: [ADR-0815](../adr/0815-operator-node-distroless-dockerfiles.md),
[ADR-0714](../adr/0714-vmafx-operator-skeleton.md), and
[ADR-1129](../adr/1129-release-container-runtime-alignment.md). Operator
development and CRD details are in [the operator guide](../development/operator.md).

## Image coordinates

| Registry | Image | Default tag | Platforms |
| --- | --- | --- | --- |
| `ghcr.io` | `vidiko/vmafx-operator` | release tag; `latest` only on the newest release | `linux/amd64`, `linux/arm64` |

Pull by digest for production deployments:

Images published after `v1.0.0-rc.2` have zstd layers and need Docker
Engine 23.0 or later, Docker Desktop 4.19 or later, Podman or containerd 1.5
or later ([what can pull them](../usage/docker.md#what-can-pull-the-images)).

```bash
docker pull ghcr.io/vidiko/vmafx-operator@sha256:<digest>
```

Verify the Sigstore signature against the publisher in the trusted release
revision. The `release-0.1.x` maintenance line and original `v0.1.0` through
`v0.1.2` releases sign inline with `docker-publish-operator-node.yml`.
When the tagged publisher calls `release-image.yml`, set `signer` to that
workflow instead. Keep the repository flag to reject signatures from
another caller. For images rebuilt on `master`, use the
[recovery identity](../development/release.md#consumer-verification-recipes).

```bash
tag=v0.1.2
signer=docker-publish-operator-node.yml
cosign verify \
  --certificate-identity="https://github.com/vidiko/vmafx/.github/workflows/${signer}@refs/tags/${tag}" \
  --certificate-github-workflow-repository=vidiko/vmafx \
  --certificate-oidc-issuer="https://token.actions.githubusercontent.com" \
  ghcr.io/vidiko/vmafx-operator@sha256:<digest>
```

## Build the image locally

```bash
docker build \
  -f docker/Dockerfile.operator \
  --target operator \
  --build-arg VMAFX_VERSION=dev \
  -t ghcr.io/vidiko/vmafx-operator:dev \
  .
```

Multi-arch (requires `docker buildx`):

```bash
docker buildx build \
  -f docker/Dockerfile.operator \
  --target operator \
  --platform linux/amd64,linux/arm64 \
  --build-arg VMAFX_VERSION=dev \
  -t ghcr.io/vidiko/vmafx-operator:dev \
  --push \
  .
```

Confirm the injected build version without Kubernetes credentials:

```bash
docker run --rm ghcr.io/vidiko/vmafx-operator:dev --version
```

## Run

```bash
docker run --rm \
  -e VMAFX_OPERATOR_METRICS_ADDR=:8080 \
  -e VMAFX_OPERATOR_HEALTH_PROBE_ADDR=:8081 \
  -e VMAFX_OPERATOR_LEADER_ELECTION=false \
  -e VMAFX_LOG_LEVEL=info \
  ghcr.io/vidiko/vmafx-operator:<tag>
```

In-cluster the operator reads kubeconfig from the service-account token
mounted by Kubernetes. The RBAC rules are managed by the Helm chart
([ADR-0699](../adr/0699-vmafx-helm-chart-k8s.md)); the image runs as
uid 65532 (`nonroot`) by default.

## Environment variables

The operator's variables, their defaults and the chart values that set them
are in the [operator's environment table](../server/operator.md#configuration-12-factor-env-vars),
generated from the platform definition. `--version` is the only process CLI
switch; runtime configuration is supplied through the environment.

## Exposed ports

| Port | Protocol | Purpose |
| --- | --- | --- |
| 8080 | TCP | Prometheus metrics |
| 8081 | TCP | Health and readiness probes (`/healthz`, `/readyz`) |

## CI release pipeline

The workflow `.github/workflows/docker-publish-operator-node.yml` fires when a
GitHub release is published and on `workflow_dispatch`. Steps 1 to 6 run in
`.github/workflows/release-image.yml`, which it calls for each image
([why](../development/ci-workflow-notes/release-image.md)). It:

1. Builds `ghcr.io/vidiko/vmafx-operator` for `linux/amd64` and `linux/arm64`
   in one job per architecture (`CGO_ENABLED=0` pure-Go binary), then merges
   the platform images into one multi-arch index.
2. Signs the pushed digest via `cosign sign --yes` (Sigstore keyless OIDC).
3. Generates a CycloneDX SBOM with `syft` and attaches it as a `cosign attest`
   predicate.
4. Uploads the SBOM JSON as a workflow artifact (90-day retention).
5. Attests GitHub-native build provenance for the pushed digest.
6. Attests an SPDX SBOM per platform image and merges the corresponding
   source images into `<tag>-source` (`.github/actions/image-licence-artifacts`,
   ADR-1513).
7. Verifies the signature, then asserts the image's `--version` output matches
   the published tag before the aggregator gate passes.

For an existing published release, follow the
[image recovery procedure](../development/release.md#release-recovery-dispatches).
Recover legacy images from `master` with the published tag as input.
Do not rerun an old image job or dispatch a legacy tag workflow. It can
move `latest` before signing and outside the promotion queue.

## Upgrade

Update the image tag (or digest) in the Helm `values.yaml`. An empty tag
defaults to `v<Chart.AppVersion>` (`deploy/helm/vmafx/values.yaml`):

```yaml
operator:
  enabled: true
  image:
    repository: ghcr.io/vidiko/vmafx-operator
    tag: "vX.Y.Z"
```

Then run `helm upgrade vmafx ./deploy/helm/vmafx -n vmafx-system`.
