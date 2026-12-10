"""Claude API usage page: what each VM service spends, from claude_meter.py's database."""

from flask import Blueprint, jsonify, render_template, request

import claude_meter

claude_bp = Blueprint("claude", __name__)


@claude_bp.route("/")
def usage_page():
    return render_template("claude_usage.html")


@claude_bp.route("/api/usage")
def usage_api():
    return jsonify(claude_meter.usage_payload(request.args.get("days")))
