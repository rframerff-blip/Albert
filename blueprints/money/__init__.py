"""The Money Machine screen. Mounted at /money."""
from flask import Blueprint

money_bp = Blueprint(
    "money", __name__, url_prefix="/money",
    template_folder="templates", static_folder="static")

from blueprints.money import routes  # noqa: E402,F401  (registers the views)
