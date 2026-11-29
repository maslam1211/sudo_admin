"""CivicSense (signed in) — replaces the Cloud Functions createCivicReport,
withdrawCivicReport, respondCivicOwnerAlert and setCivicLeaderboardVisibility.

    POST /api/v1/civic/reports                          {clientRequestId, category, location, evidenceIds,
                                                         vehicleNumber?, description?, address?, landmark?,
                                                         termsVersion} -> {reportId, docId, status}
    POST /api/v1/civic/reports/{docId}/withdraw
    GET  /api/v1/civic/reports/{docId}/evidence/{index}  the reporter's own photo
    POST /api/v1/civic/alerts/{alertId}/respond          {action: acknowledge|resolve|dispute, reason?}
    POST /api/v1/civic/leaderboard-visibility            {visible}

Evidence photos are uploaded first to POST /api/v1/uploads (kind
civic_evidence, requestId = clientRequestId) and passed here by id.
"""

from __future__ import annotations

import json

from django.http import HttpResponse
from ninja import Router

from civic import service

from .. import firebase, ratelimit
from ..errors import ApiError
from ..security import firebase_auth

router = Router(tags=['civic'], auth=firebase_auth)

WRITES_PER_UID_HOUR = 120


def _body(request) -> dict:
    try:
        data = json.loads(request.body or b'{}')
    except (TypeError, ValueError):
        raise ApiError('invalid-argument', 'Invalid request.')
    if not isinstance(data, dict):
        raise ApiError('invalid-argument', 'Invalid request.')
    return data


def _write(request) -> str:
    uid = request.auth.uid
    ratelimit.hit(f'civic-write:{uid}', limit=WRITES_PER_UID_HOUR, window_seconds=3600)
    return uid


@router.post('/civic/reports')
def create_report(request):
    return service.create_report(firebase.firestore_db(), _write(request), _body(request))


@router.post('/civic/reports/{doc_id}/withdraw')
def withdraw_report(request, doc_id: str):
    return service.withdraw_report(firebase.firestore_db(), _write(request), doc_id)


@router.get('/civic/reports/{doc_id}/evidence/{index}')
def report_evidence(request, doc_id: str, index: int):
    data, content_type = service.reporter_evidence(firebase.firestore_db(), request.auth.uid, doc_id, index)
    response = HttpResponse(data, content_type=content_type)
    response['Cache-Control'] = 'private, max-age=300'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@router.post('/civic/alerts/{alert_id}/respond')
def respond_alert(request, alert_id: str):
    return service.respond_owner_alert(firebase.firestore_db(), _write(request), {**_body(request), 'alertId': alert_id})


@router.post('/civic/leaderboard-visibility')
def leaderboard_visibility(request):
    return service.set_leaderboard_visibility(firebase.firestore_db(), _write(request),
                                              _body(request).get('visible') is True)
