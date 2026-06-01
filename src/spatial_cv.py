"""
Spatial cross-validation utilities for heat-analysis ML workflow.

Receives: Feature and label arrays, fold definitions, and coordinates.
Produces: Cross-validation splits and metrics for spatially robust model evaluation.
"""

import logging
from typing import Tuple, List, Dict, Any
import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix
from sklearn.model_selection import GroupKFold


# Receives: Coordinate array, requested splits, and a max grid search limit.
# Produces: Group ids with enough unique groups for stable GroupKFold when possible.
def build_adaptive_spatial_groups(coords: np.ndarray, requested_splits: int, max_grid_size: int = 256) -> np.ndarray:
    if coords.ndim != 2 or coords.shape[1] != 2:
        raise ValueError(f"coords must have shape (n_samples, 2); received {coords.shape}")

    x = coords[:, 0].astype(np.float64)
    y = coords[:, 1].astype(np.float64)

    x_min, x_max = float(np.min(x)), float(np.max(x))
    y_min, y_max = float(np.min(y)), float(np.max(y))
    x_range = max(x_max - x_min, 1e-12)
    y_range = max(y_max - y_min, 1e-12)

    x_norm = (x - x_min) / x_range
    y_norm = (y - y_min) / y_range

    # Start with roughly sqrt(k) bins per axis and increase until enough groups exist.
    grid_size = max(2, int(np.ceil(np.sqrt(max(2, requested_splits)))))
    while grid_size <= max_grid_size:
        x_bin = np.minimum((x_norm * grid_size).astype(np.int64), grid_size - 1)
        y_bin = np.minimum((y_norm * grid_size).astype(np.int64), grid_size - 1)
        groups = y_bin * grid_size + x_bin
        unique_groups = int(np.unique(groups).size)
        if unique_groups >= max(2, requested_splits):
            return groups
        grid_size *= 2

    # Return best-effort groups if geometry is too narrow to reach requested_splits.
    x_bin = np.minimum((x_norm * max_grid_size).astype(np.int64), max_grid_size - 1)
    y_bin = np.minimum((y_norm * max_grid_size).astype(np.int64), max_grid_size - 1)
    return y_bin * max_grid_size + x_bin

# Receives: Features X, labels y, coordinates (as array), number of folds, and model parameters.
# Produces: List of fold metrics and trained models.
def spatial_cross_validate(
    X: np.ndarray,
    y: np.ndarray,
    coords: np.ndarray,
    n_splits: int = 5,
    n_estimators: int = 300,
    max_depth: int = 20,
    random_state: int = 42,
    logger: logging.Logger | None = None,
) -> Tuple[List[Dict[str, Any]], List[RandomForestClassifier]]:
    """
    Perform spatial cross-validation using GroupKFold on coordinate-based groups.
    Inputs:
        X: Feature array (n_samples, n_features)
        y: Label array (n_samples,)
        coords: Coordinate array (n_samples, 2) for grouping (e.g., pixel or tile locations)
        n_splits: Number of folds
        n_estimators, max_depth, random_state: RF params
    Outputs:
        List of metrics per fold, list of trained models
    """
    groups = build_adaptive_spatial_groups(coords, requested_splits=n_splits)
    unique_group_count = int(np.unique(groups).size)
    effective_splits = min(int(n_splits), unique_group_count)
    if effective_splits < 2:
        raise ValueError(
            "Spatial CV requires at least 2 distinct spatial groups after adaptive grouping. "
            f"Found {unique_group_count} group(s)."
        )

    if logger is not None:
        logger.info(
            "Spatial CV grouping: requested_splits=%s | effective_splits=%s | groups=%s",
            n_splits,
            effective_splits,
            unique_group_count,
        )

    gkf = GroupKFold(n_splits=effective_splits)
    metrics_list = []
    models = []
    for fold, (train_idx, test_idx) in enumerate(gkf.split(X, y, groups=groups)):
        X_train, X_test = X[train_idx], X[test_idx]
        y_train, y_test = y[train_idx], y[test_idx]
        model = RandomForestClassifier(
            n_estimators=n_estimators,
            max_depth=max_depth,
            random_state=random_state,
            n_jobs=-1,
            class_weight="balanced_subsample",
        )
        model.fit(X_train, y_train)
        y_pred = model.predict(X_test)
        metrics = {
            "fold": fold,
            "requested_splits": int(n_splits),
            "effective_splits": int(effective_splits),
            "group_count": int(unique_group_count),
            "accuracy": float(accuracy_score(y_test, y_pred)),
            "balanced_accuracy": float(balanced_accuracy_score(y_test, y_pred)),
            "confusion_matrix": confusion_matrix(y_test, y_pred, labels=[1, 2, 3]).tolist(),
            "classification_report": classification_report(y_test, y_pred, labels=[1, 2, 3], output_dict=True),
            "train_samples": int(len(y_train)),
            "test_samples": int(len(y_test)),
        }
        metrics_list.append(metrics)
        models.append(model)
        if logger is not None:
            logger.info(
                "Spatial CV fold=%s | train_samples=%s | test_samples=%s | balanced_accuracy=%.4f",
                fold,
                len(y_train),
                len(y_test),
                metrics["balanced_accuracy"],
            )
    return metrics_list, models
