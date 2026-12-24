- The Helm chart defaults for operator, server, controller, and node
  ([`values.yaml`](deploy/helm/vmafx/values.yaml)) now use repositories under
  `ghcr.io/vidiko/`. Images published before the move keep their original
  names. To keep using a pre-move image, set the component's
  `<component>.image.repository` in your Helm values. For the server, set
  `image.repository`. The getting-started, operator and gRPC server guides now
  run the published `v0.1.0` images from `ghcr.io/vidiko/`.
