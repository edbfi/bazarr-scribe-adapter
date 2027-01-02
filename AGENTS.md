# Compatibility

Target only the latest stable releases of Bazarr and Lingarr. When an upstream
API changes, update the integration and its tests together. Keep one supported
API path per service.

Until the adapter's first release, changes can break earlier adapter snapshots.
Avoid compatibility shims for them.

# Repository

For repository structure, README layout and shared CI, follow the current guidance in [edbfi-ci](https://github.com/edbfi/edbfi-ci).
