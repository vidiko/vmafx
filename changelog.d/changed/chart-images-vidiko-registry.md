- The Helm chart defaults for operator, server, controller, and node
  ([`values.yaml`](deploy/helm/vmafx/values.yaml)) and the E2E images now use
  repositories under `ghcr.io/vidiko/`. Images published
  before the move keep their original names. To keep using a pre-move image,
  set the component's `<component>.image.repository` in your Helm values.
  For the server, set `image.repository`.
