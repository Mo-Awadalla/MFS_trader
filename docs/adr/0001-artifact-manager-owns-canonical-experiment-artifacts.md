# Keep evidence storage independent of experiment identity

Resolving an artifact must work during registry recovery, when the index may be unavailable. The [artifact manager](../../experiments/artifacts.py) therefore accepts an identifier without querying the registry. File existence alone cannot authorize a lifecycle transition.
