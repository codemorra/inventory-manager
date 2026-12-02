# Offline API documentation assets

The runtime serves these unmodified browser distributions from the API origin.
No npm installation of either UI is needed.

| Directory    | npm tarball                | License    |
| ------------ | -------------------------- | ---------- |
| `swagger-ui` | `swagger-ui-dist@5.36.0`   | Apache-2.0 |
| `redoc`      | `redoc@2.5.4` (standalone) | MIT        |

The adjacent license files include notices for bundled code, including ReDoc's
embedded search worker. The upstream bundles are preserved byte for byte.
Verify them with `sha256sum -c SHA256SUMS` from this directory. When updating,
use pinned npm tarballs, verify their registry integrity, and update the
checksums and license files. Only the browser files and notices are required.
