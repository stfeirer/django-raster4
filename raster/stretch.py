"""
Contrast stretches for the multi-band colour endpoint (``timeseries/rgb``).

A stretch maps a band's values to ``s`` in [0, 1]; gamma and the conversion
to bytes follow. These definitions are this package's own (they are not
copied from another program, whose formulas may differ in detail):

==========  =================================================================
linear      ``s = (v - lo) / (hi - lo)`` clipped to [0, 1], ``lo``/``hi`` the
            band's min and max. When ``lo == hi`` a value equal to them is
            0.5 (mid grey), lower values 0 and higher 1.
percentile  linear, with ``lo``/``hi`` the ``clip`` percentiles of the band's
            distribution
stddev      linear, with ``lo, hi = mean -/+ n_std * std``
histeq      ``s = F(v)``, the band's cumulative distribution function
gamma       ``s ** (1 / gamma)`` after the stretch: gamma above 1 brightens
            the middle tones, below 1 darkens them
bytes       ``floor(255 * s + 0.5)``
==========  =================================================================

The distribution (``BandDistribution``) is pooled from the 100-bin
histograms the parser stores per layer and band
(``RasterLayerBandMetadata.hist_values`` / ``hist_bins``): the pixels of a
bin are taken as spread evenly over the bin, and each layer's pixels are
weighted as in ``raster.timeseries.series_band_statistics``. The pooled
CDF is then piecewise linear and computed exactly for that model (no grid),
so no pixel data is read. A percentile from it is within one bin width
(1/100 of that layer's range) of the percentile of the values themselves.
"""
import math

import numpy


class BandDistribution:
    """
    A piecewise-linear cumulative distribution: ``xs`` strictly increasing,
    ``fs`` the CDF there, non-decreasing from 0 to 1.
    """

    def __init__(self, xs, fs):
        self.xs = xs
        self.fs = fs

    @classmethod
    def from_histograms(cls, histograms):
        """
        Pool ``(edges, counts, weight)`` histograms: ``edges`` has one more
        entry than ``counts``, ``weight`` is the weight of one pixel. A
        histogram that is empty, has a non-positive or non-finite weight,
        unsorted or non-finite edges, or negative counts is left out. None
        when nothing is left.

        Each bin adds the density ``weight * count / width`` over its width;
        sweeping the sorted bin edges, the density changes by a known step
        at each, and the CDF at an edge is the sum of density * gap so far.

        A histogram narrower than ``NARROWEST`` (1e-9) of the pooled range
        (the range of the central 98% of the pooled pixel mass: from the 1%
        to the 99% weighted quantile of the layers' low and high edges, so
        one layer with a far outlier does not set it, review 2 N2)
        is first made one bin of that width around its centre. The parser
        stores a near-constant band as bins as narrow as 2e-18; their
        density next to a wide histogram's is so large that adding and
        removing it in the sweep lost the wide one to rounding (review 1
        F6). The change moves those pixels by at most 1e-9 of the range.
        """
        valid = []
        for edges, counts, weight in histograms:
            edges = numpy.asarray(edges, dtype=numpy.float64)
            counts = numpy.asarray(counts, dtype=numpy.float64)
            if (edges.ndim != 1 or counts.ndim != 1 or len(counts) == 0 or len(edges) != len(counts) + 1
                    or not (weight > 0 and math.isfinite(weight))):
                continue
            widths = numpy.diff(edges)
            if not (numpy.isfinite(edges).all() and (widths > 0).all() and (counts >= 0).all() and counts.sum() > 0):
                continue
            valid.append((edges, counts, weight))
        if not valid:
            return None
        # The pooled range without the outer 1% of the pixel mass on each
        # side: one layer with a far outlier (an unflagged fill value) must
        # not widen every other layer to 1e-9 of its range (review 2 N2).
        masses = numpy.array([weight * counts.sum() for _, counts, weight in valid])
        low = _weighted_quantile(numpy.array([edges[0] for edges, _, _ in valid]), masses, 0.01)
        high = _weighted_quantile(numpy.array([edges[-1] for edges, _, _ in valid]), masses, 0.99)
        with numpy.errstate(over='ignore'):
            span = high - low
        narrowest = cls.NARROWEST * span if math.isfinite(span) and span > 0 else 0.0

        positions, steps = [], []
        for edges, counts, weight in valid:
            if edges[-1] - edges[0] < narrowest:
                centre = edges[0] / 2 + edges[-1] / 2
                edges = numpy.array([centre - narrowest / 2, centre + narrowest / 2])
                counts = numpy.array([counts.sum()])
            with numpy.errstate(over='ignore'):
                density = weight * counts / numpy.diff(edges)
            if not numpy.isfinite(density).all():
                continue
            positions.append(edges)
            steps.append(numpy.diff(numpy.concatenate(([0.0], density, [0.0]))))
        if not positions:
            return None
        positions = numpy.concatenate(positions)
        steps = numpy.concatenate(steps)
        order = numpy.argsort(positions, kind='stable')
        positions, steps = positions[order], steps[order]
        # The density right of each position; rounding can leave a tiny
        # negative where a bin ends.
        density = numpy.maximum(numpy.cumsum(steps), 0.0)
        cumulative = numpy.concatenate(([0.0], numpy.cumsum(density[:-1] * numpy.diff(positions))))
        total = cumulative[-1]
        if not (total > 0 and math.isfinite(total)):
            return None
        fs = numpy.minimum(numpy.maximum.accumulate(cumulative / total), 1.0)
        # One entry per position (no mass between equal positions: keep the last).
        keep = numpy.concatenate((numpy.diff(positions) > 0, [True]))
        xs, fs = positions[keep], fs[keep]
        fs[-1] = 1.0
        return cls(xs, fs)

    # Below this a CDF value counts as 0, above 1 - this as 1 (rounding).
    TOLERANCE = 1e-12
    # Histograms narrower than this share of the pooled range are widened.
    NARROWEST = 1e-9

    def quantile(self, q):
        """
        The smallest value x with F(x) >= q, for q in [0, 1]: for q = 0 the
        low edge of the first bin with pixels, for q = 1 the high edge of
        the last one. q within TOLERANCE of 0 or 1 counts as 0 or 1, so the
        result never decreases as q grows (review 1 F6: clip=0,1e-10 could
        give lo > hi).
        """
        xs, fs = self.xs, self.fs
        if q <= self.TOLERANCE:
            return float(xs[int(numpy.argmax(fs > self.TOLERANCE)) - 1])
        if q >= 1 - self.TOLERANCE:
            return float(xs[int(numpy.argmax(fs >= 1 - self.TOLERANCE))])
        i = int(numpy.searchsorted(fs, q, side='left'))
        # fs[i - 1] < q <= fs[i]
        return float(xs[i - 1] + (q - fs[i - 1]) / (fs[i] - fs[i - 1]) * (xs[i] - xs[i - 1]))

    def cdf(self, values):
        """F(values): 0 below the lowest edge, 1 above the highest, NaN for NaN."""
        return numpy.interp(values, self.xs, self.fs, left=0.0, right=1.0)


def _weighted_quantile(values, masses, q):
    """The smallest of ``values`` at which the share of ``masses`` at or below it reaches q."""
    order = numpy.argsort(values, kind='stable')
    shares = numpy.cumsum(masses[order]) / masses.sum()
    return float(values[order][min(int(numpy.searchsorted(shares, q)), len(values) - 1)])


def linear_stretch(values, low, high):
    """``(values - low) / (high - low)`` clipped to [0, 1]; NaN stays NaN; see the module doc for low == high."""
    with numpy.errstate(invalid='ignore', over='ignore'):
        if high > low:
            if math.isfinite(high - low):
                stretched = (values - low) / (high - low)
            else:
                # high - low overflows float64 (review 1 F5): the same
                # ratio with both sides halved.
                stretched = (values / 2 - low / 2) / (high / 2 - low / 2)
        else:
            stretched = numpy.where(values < low, 0.0, numpy.where(values > high, 1.0, 0.5))
            stretched[numpy.isnan(values)] = numpy.nan
        return numpy.clip(stretched, 0.0, 1.0)


def stretched_to_bytes(stretched, gamma):
    """``floor(255 * s ** (1 / gamma) + 0.5)`` as uint8, ``s`` clipped to [0, 1]; NaN gives 0."""
    stretched = numpy.clip(numpy.nan_to_num(stretched, nan=0.0), 0.0, 1.0)
    if gamma != 1:
        stretched = stretched ** (1.0 / gamma)
    return numpy.floor(255.0 * stretched + 0.5).astype(numpy.uint8)
