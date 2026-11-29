---
checkout:
  ref: ${{ inputs.snapshot }}
  pull-request: false
network:
  allowed:
    - defaults
    - github
    - bazel
    - dart
    - dotnet
    - elixir
    - go
    - java
    - kotlin
    - node
    - php
    - python
    - rust
    - swift
    - https://opentelemetry.io
---
