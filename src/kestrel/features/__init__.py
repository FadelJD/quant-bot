"""Feature layer: pure, causal ``DataFrame -> DataFrame`` functions with declared lookbacks."""

from kestrel.features.builder import FeatureBuilder, build_features, spec_hash
from kestrel.features.causality import (
    CausalityError,
    Mismatch,
    assert_causal,
    compare_overlap,
    feature_fn,
    find_lookahead,
    scan_package,
    scan_source,
)
from kestrel.features.cross_sectional import add_cross_sectional, cross_sectional_outputs
from kestrel.features.indicators import worked_frame
from kestrel.features.registry import (
    FEATURES,
    FeatureSpec,
    canonical_name,
    check_requires,
    feature_name,
    feature_table,
    lookback_of,
    outputs_of,
    parse_feature_name,
    register,
    resolve,
)

__all__ = [
    "FEATURES",
    "CausalityError",
    "FeatureBuilder",
    "FeatureSpec",
    "Mismatch",
    "add_cross_sectional",
    "assert_causal",
    "build_features",
    "canonical_name",
    "check_requires",
    "compare_overlap",
    "cross_sectional_outputs",
    "feature_fn",
    "feature_name",
    "feature_table",
    "find_lookahead",
    "lookback_of",
    "outputs_of",
    "parse_feature_name",
    "register",
    "resolve",
    "scan_package",
    "scan_source",
    "spec_hash",
    "worked_frame",
]
