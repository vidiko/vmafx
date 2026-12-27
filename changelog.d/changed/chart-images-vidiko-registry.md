- The Helm chart defaults for operator, server, controller, and node
  ([`values.yaml`](deploy/helm/vmafx/values.yaml)) now use repositories under
  `ghcr.io/vidiko/`. Images published before the move keep their original
  names. To keep using a pre-move image, set both the component's
  `<component>.image.repository` and `<component>.image.tag` in your Helm
  values; for the server, set `image.repository` and `image.tag`. An empty tag
  follows the chart's `appVersion`, so without your previous tag an upgrade
  asks the old repository for a newer image. The getting-started,
  operator and gRPC server guides now run the published `v0.1.0` images from
  `ghcr.io/vidiko/`.
