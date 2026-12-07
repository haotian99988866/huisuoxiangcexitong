import json

import pymysql
from flask import g, jsonify, request

import announcements
import check_alerts
import hotels
import service_posts
import model_photos
import venue_recommendations
from tenants import public_config


def parse_webhook_payload(req):
    proof_upload = req.path == "/member-deposit"
    hotel_upload = req.path == "/admin-hotel-save"
    delivery_upload = req.path == "/admin-delivery-upload"
    recommendation_upload = req.path == "/admin-venue-recommendation-save"
    publish_upload = req.path == "/admin-channel-publish-upload"
    if hotel_upload or delivery_upload or recommendation_upload or publish_upload:
        try:
            data = json.loads(req.form.get("payload", ""))
        except (ValueError, TypeError):
            return {"error": ("上传资料格式无效", 400)}
        if isinstance(data, dict):
            data["action"] = (
                "admin_venue_recommendation_save" if recommendation_upload else
                "admin_channel_publish_upload" if publish_upload else
                "admin_delivery_staff_upload" if delivery_upload else "admin_hotel_save"
            )
    else:
        data = (
            {**req.form, "action": "member_deposit"} if proof_upload else req.get_json(silent=True)
        )

    if not isinstance(data, dict):
        return {"error": ("请求体须为 JSON 对象", 400)}

    action = data.get("action")
    if not isinstance(action, str):
        return {"error": ("请提供有效的操作类型", 400)}

    return {
        "data": data,
        "action": action,
        "proof_upload": proof_upload,
        "hotel_upload": hotel_upload,
        "delivery_upload": delivery_upload,
        "recommendation_upload": recommendation_upload,
        "publish_upload": publish_upload,
    }


def _tenant_config(_data):
    return jsonify({"tenant": public_config(g.tenant) if g.tenant else None})


def _get_hotels(data):
    try:
        return jsonify(hotels.catalog(data))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except pymysql.MySQLError:
        import api_server
        api_server.logger.exception("Hotel catalog unavailable")
        return jsonify({"error": "酒店推荐暂不可用，请稍后重试"}), 503


def _get_venue_recommendations(data):
    try:
        return jsonify(venue_recommendations.catalog(data))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except pymysql.MySQLError:
        import api_server
        api_server.logger.exception("Venue recommendations unavailable")
        return jsonify({"error": "会所推荐暂不可用，请稍后重试"}), 503


def _get_announcements(data):
    try:
        result = announcements.catalog(data.get("page", 1), region=data.get("region", "all"))
        if result is None:
            return jsonify({"error": "公告不存在或已下架"}), 404
        response = jsonify(result)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except pymysql.MySQLError:
        import api_server
        api_server.logger.exception("Announcement service unavailable")
        return jsonify({"error": "公告暂不可用，请稍后重试"}), 503


def _get_announcement(data):
    try:
        result = announcements.detail(data.get("id"))
        if result is None:
            return jsonify({"error": "公告不存在或已下架"}), 404
        response = jsonify(result)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except pymysql.MySQLError:
        import api_server
        api_server.logger.exception("Announcement service unavailable")
        return jsonify({"error": "公告暂不可用，请稍后重试"}), 503


def _get_service_posts(data):
    return _service_read(data, detail=False)


def _check_alerts_read(data, *, detail):
    if g.tenant is not None:
        return jsonify({"error": "此租户入口未开放查车提醒"}), 403
    try:
        result = check_alerts.detail(data.get("id")) if detail else check_alerts.catalog(data.get("page", 1))
        if result is None:
            return jsonify({"error": "提醒不存在或已下架"}), 404
        response = jsonify(result)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except pymysql.MySQLError:
        import api_server
        api_server.logger.exception("Check notices unavailable")
        return jsonify({"error": "查车提醒暂不可用，请稍后重试"}), 503


def _get_service_post(data):
    return _service_read(data, detail=True)


def _service_read(data, *, detail):
    try:
        result = (service_posts.detail(data.get("category"), data.get("id")) if detail
                  else service_posts.catalog(data.get("category"), data.get("page", 1),
                      query=data.get("query", ""), layout=data.get("layout", ""),
                      transaction=data.get("transaction", "all"), min_price=data.get("min_price", ""),
                      max_price=data.get("max_price", ""), price_status=data.get("price_status", "all")))
        if result is None:
            return jsonify({"error": "服务消息不存在或已下架"}), 404
        response = jsonify(result)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except pymysql.MySQLError:
        import api_server
        api_server.logger.exception("Service feed unavailable")
        return jsonify({"error": "服务消息暂不可用，请稍后重试"}), 503


def _model_photos_read(data, *, detail):
    if g.tenant is not None:
        return jsonify({"error": "此租户入口未开放模特写真"}), 403
    try:
        result = (model_photos.detail(data.get("id")) if detail
                  else model_photos.catalog(data.get("page", 1), data.get("kind", "all"),
                                            query=data.get("query", "")))
        if result is None:
            return jsonify({"error": "写真作品不存在"}), 404
        response = jsonify(result)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    except pymysql.MySQLError:
        import api_server
        api_server.logger.exception("Model photo catalog unavailable")
        return jsonify({"error": "写真作品暂不可用，请稍后重试"}), 503


def _channel_published_read(data, *, detail):
    if g.tenant is not None:
        return jsonify({"error": "此租户入口未开放内容专区"}), 403
    import channel_publishing
    try:
        if detail and not data.get("id"):
            raise ValueError("内容编号无效")
        result = channel_publishing.public_catalog(data.get("id") if detail else None, data.get("page", 1))
        if result is None:
            return jsonify({"error": "内容不存在或已下架"}), 404
        response = jsonify(result)
        response.headers["Cache-Control"] = "private, no-store"
        return response
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    except pymysql.MySQLError:
        import api_server
        api_server.logger.exception("Channel content unavailable")
        return jsonify({"error": "内容专区暂不可用，请稍后重试"}), 503


# Public read actions migrated out of api_server.webhook; other actions stay in webhook().
PUBLIC_READ_HANDLERS = {
    "tenant_config": _tenant_config,
    "get_hotels": _get_hotels,
    "get_venue_recommendations": _get_venue_recommendations,
    "get_announcements": _get_announcements,
    "get_announcement": _get_announcement,
    "get_service_posts": _get_service_posts,
    "get_service_post": _get_service_post,
    "get_check_alerts": lambda data: _check_alerts_read(data, detail=False),
    "get_check_alert": lambda data: _check_alerts_read(data, detail=True),
    "get_model_photos": lambda data: _model_photos_read(data, detail=False),
    "get_model_photo": lambda data: _model_photos_read(data, detail=True),
    "get_published_posts": lambda data: _channel_published_read(data, detail=False),
    "get_published_post": lambda data: _channel_published_read(data, detail=True),
}


def try_public_read_handlers(action, data):
    handler = PUBLIC_READ_HANDLERS.get(action)
    if handler is None:
        return None
    return handler(data)