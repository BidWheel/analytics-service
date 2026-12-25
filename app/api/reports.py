from flask import Blueprint, jsonify, request

from app.core.auth import require_api_key
from app.db.session import get_db
from app.schemas.pagination import PageMeta
from app.schemas.query import DailyReportParams
from app.schemas.report import DailyReportTotals, DailyStatRead
from app.services.queries import daily_report

bp = Blueprint("reports", __name__, url_prefix="/reports")
bp.before_request(require_api_key)


@bp.get("/daily")
def daily_events_report():
    params = DailyReportParams.model_validate(request.args.to_dict())  # -> 422 on bad params
    rows, total_rows, by_type = daily_report(get_db(), params)
    totals = DailyReportTotals(count=sum(by_type.values()), by_event_type=by_type)
    return jsonify(
        items=[DailyStatRead.model_validate(r).model_dump(mode="json") for r in rows],
        totals=totals.model_dump(),
        pagination=PageMeta.build(params.page, params.page_size, total_rows).model_dump(),
    )
