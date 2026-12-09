from django.urls import path, re_path
from . import civic_web, views
from admin_app import checkout_views

urlpatterns = [
    path('', views.index, name='index'),
    path('terms/', views.terms, name='terms'),
    path('privacy/', views.privacy, name='privacy'),
    path('how-it-works/', views.how_it_works, name='how_it_works'),
    path('features/', views.features, name='features'),
    path('fleet/', views.fleet, name='fleet'),
    path('help/', views.help_page, name='help'),
    path('civic-sense/', views.civic_sense, name='civic_sense'),
    path('civic-sense/report/', civic_web.report_page, name='civic_report'),
    path('civic-sense/my-reports/', civic_web.my_reports_page, name='civic_my_reports'),
    path('civic-sense/web/otp/send', civic_web.otp_send, name='civic_web_otp_send'),
    path('civic-sense/web/otp/resend', civic_web.otp_resend, name='civic_web_otp_resend'),
    path('civic-sense/web/otp/verify', civic_web.otp_verify, name='civic_web_otp_verify'),
    path('civic-sense/web/sign-out', civic_web.sign_out, name='civic_web_sign_out'),
    path('civic-sense/web/terms', civic_web.accept_terms, name='civic_web_terms'),
    path('civic-sense/web/photos', civic_web.upload_photo, name='civic_web_photo'),
    path('civic-sense/web/reports', civic_web.create_report, name='civic_web_reports'),
    path('civic-sense/web/reports/<str:doc_id>/withdraw', civic_web.withdraw_report, name='civic_web_withdraw'),
    path('civic-sense/web/reports/<str:doc_id>/photos/<int:index>', civic_web.report_photo, name='civic_web_report_photo'),
    # Mobile shares https://sudotag.com/r/{CODE} (no trailing slash).
    # Accept both forms so APPEND_SLASH / nginx never 404 the invite.
    re_path(
        r'^r/(?P<code>[A-Za-z0-9]+)/?$',
        views.referral_invite,
        name='referral_invite',
    ),
    path('buy/', checkout_views.buy_now, name='buy_now'),
    path('buy/success/', checkout_views.buy_success, name='buy_success'),
    path('buy/failed/', checkout_views.buy_failure, name='buy_failure'),
    path('buy/cancelled/', checkout_views.buy_cancelled, name='buy_cancelled'),
    path('buy/pending/', checkout_views.buy_pending, name='buy_pending'),
]
