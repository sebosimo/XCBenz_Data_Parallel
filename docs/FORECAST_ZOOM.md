# Forecast zoom v1

The common-domain map worker generates one fine grid. It subsamples the original grid at the same locations to retain the split binaries, palettes, terrain mask, compact startup manifests and full timeline. Set `ENABLE_FORECAST_ZOOM=false` to suppress the additional packages on new runs. Runs without packages remain valid.

| Model | Products | Size | Spacing |
|---|---|---|---|
| CH1 | Wind, Rain, Sun/Rain, Clouds | 1561 × 761 | 0.01° |
| CH2 | Wind | 781 × 381 | 0.02° |

CH2 scalar grids already have 0.02° spacing. Lift/Sink and its direction overlay use their own contracts. Zoom Wind requires the standard base stride of two.

The optional `zoom_v1` field on a full metadata step is the lowercase SHA-256 of the entire index. Replace the step URL's `.bin` with `.<first 16 hex characters>.xvz`. For clouds, the total layer owns the bundle. Other cloud layers carry the same digest as `cloud_zoom_v1` and use the sibling total layer URL.

The index starts with ASCII `XVZ1` and a little-endian uint32 tile count, then one 40-byte record per tile in row-major order. Each record contains a uint32 absolute byte offset, uint32 compressed length and the 32 raw SHA-256 bytes of that block. Blocks are consecutive, with no gaps or trailing data. The first 2,808 bytes cover the CH1 index and the first 808 cover CH2.

Each block is an independently gzipped XVT1 tile with a 160 × 112 core and one-cell halo. Channel encodings match the base value tiles. Wind is interleaved U/V. Cloud sections occur in total, low, mid and high order. The grid begins at 0.8° E and 42.4° N and runs east and north. To align with the existing float32 sampling, subdivide the original full axes using the same endpoints.

The publisher checks hashes during merge, export and output validation. Serve byte ranges without HTTP content coding and expose Content-Range across origins. Readers keep the base map visible if an index or block cannot be verified.
