- Tiny-model registry: unsigned entries may omit `sigstore_bundle`; the validator
  [`ai/scripts/validate_model_registry.py`](ai/scripts/validate_model_registry.py) requires every
  declared bundle path to stay under the registry directory and name an existing `.sigstore.json`
  file.
