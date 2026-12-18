/* Compile with -ffp-contract=off. Keep the same float32 operation order as
 * _VerticalWeights.apply and _HorizontalWeights.apply, including NaNs. */
#include <math.h>
#include <stddef.h>
#include <stdint.h>

static inline float sample(const unsigned char *data, size_t stride,
                           const double *ref, const double *scale,
                           size_t level, size_t col) {
    const unsigned char *p = data + stride * level + 2 * col;
    return (float)(ref[level] + scale[level] * (256 * p[0] + p[1]));
}

/* Thermal projection needs every cell. Write float32 directly, without
 * allocating an extra double-precision row for every level. */
void wind_unpack(const unsigned char *data, size_t levels, size_t cells, size_t stride,
                 const double *ref, const double *scale, float *out) {
    for (size_t k = 0; k < levels; ++k)
        for (size_t j = 0; j < cells; ++j)
            out[k * cells + j] = sample(data, stride, ref, scale, k, j);
}

int wind_gather(const unsigned char *data, size_t levels, size_t cells, size_t stride,
                const double *ref, const double *scale, size_t n,
                const int64_t *col, const int32_t *lower, const float *fraction,
                const unsigned char *valid, int reverse, float *out) {
    if (levels < 2) return 1;
    for (size_t i = 0; i < n; ++i) {
        if ((size_t)col[i] >= cells || (size_t)lower[i] >= levels - 1) return 1;
        if (!valid[i]) {
            out[i] = NAN;
            continue;
        }
        size_t k = reverse ? levels - 1 - lower[i] : (size_t)lower[i];
        float x = sample(data, stride, ref, scale, k, col[i]);
        float y = sample(data, stride, ref, scale, reverse ? k - 1 : k + 1, col[i]);
        out[i] = x + fraction[i] * (y - x);
    }
    return 0;
}

int wind_triangles(const float *values, size_t cells, const int32_t *vertices,
                   const float *weights, size_t n, float *out) {
    for (size_t i = 0; i < n; ++i) {
        size_t a = vertices[3*i], b = vertices[3*i+1], c = vertices[3*i+2];
        if (a >= cells || b >= cells || c >= cells) return 1;
        out[i] = (values[a] * weights[3*i] + values[b] * weights[3*i+1])
                 + values[c] * weights[3*i+2];
    }
    return 0;
}
