# `.github/workflows/`

[GitHub Actions only discovers workflow files directly in this directory](https://docs.github.com/en/actions/writing-workflows/about-workflows) and ignores subdirectories, so every workflow `.yml` file must live here.

The files here are reusable workflows that other repositories call with `uses:`, centrally executed workflows that run against opted-in or automatically discovered repositories, and workflows that run only for this repository. See the [layout in `CONTRIBUTING.md`](../../CONTRIBUTING.md#layout) for where each kind keeps its docs and scripts.
