"""
utils package for QA automation pipeline
"""
import os
import shutil

# Ensure optional custom Node.js directory is discoverable across all validator subshells
_node_dir = os.environ.get("NODE_BIN_DIR", "").strip()
if _node_dir and os.path.isdir(_node_dir) and _node_dir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _node_dir + os.pathsep + os.environ.get("PATH", "")

from utils.naming import (
    get_module_slug,
    get_pom_class_name,
    get_pom_file_name,
    get_pom_file_stem,
    get_pom_import_path,
    get_spec_file_name,
    get_spec_file_stem,
    get_handoff_file_name,
    get_domain_slug,
    get_pom_path,
    get_spec_path,
    get_handoff_path,
    get_auth_state_path,
)
