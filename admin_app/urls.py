from django.urls import path, include
from django.views.generic import RedirectView

from . import views
from scan_security import views as scan_security_views
from sales import views as sales_views
from . import analytics_views
from . import asset_views
from . import admin_auth_views
from . import customer_admin_views
from . import order_delete_views
from . import checkout_views
from . import checkout_coupon_views
from . import referral_views
from . import app_version_views
from . import firebase_usage_views
from . import wallet_views
from . import partner_views
from . import fleet_views
from . import promotion_notification_views
from . import civic_sense_views
from . import civic_admin_views
from . import qr_design_views
from usage import views as usage_views
from .multipurpose_admin import (
    assign_multipurpose_qr,
    delete_multipurpose_qr,
    lookup_registered_user,
    manage_multipurpose_qr,
    manage_multipurpose_qrs,
)

urlpatterns = [
    # /admin/ with no extra path — otherwise 404; login view sends to PIN gate if needed
    path(
        '',
        RedirectView.as_view(pattern_name='admin_login', permanent=False),
        name='admin_index',
    ),
    path('verify-auth-pin/', views.verify_auth_pin, name='verify_auth_pin'),
    path('access/', views.admin_access_menu, name='admin_access_menu'),
    path('login/', views.admin_login, name='admin_login'),
    path('login/otp/send/', views.admin_login_otp_send, name='admin_login_otp_send'),
    path('login/otp/resend/', views.admin_login_otp_resend, name='admin_login_otp_resend'),
    path('login/otp/verify/', views.admin_login_otp_verify, name='admin_login_otp_verify'),
    path('register-admin/', views.register_admin, name='register_admin'),
    path('dashboard/', views.dashboard, name='dashboard'),
    path('dashboard/active-tag-extra/', views.set_active_tag_extra, name='set_active_tag_extra'),
    path('active-qr-count/', views.active_qr_count, name='active_qr_count'),
    path('analytics/', analytics_views.analytics_page, name='analytics'),
    path('usage/', usage_views.usage_page, name='usage_analytics'),
    path('login/2fa/', admin_auth_views.admin_login_2fa, name='admin_login_2fa'),
    path('security/setup/', admin_auth_views.admin_security_setup, name='admin_security_setup'),
    path('security/', admin_auth_views.admin_account_security, name='admin_account_security'),
    path('customers/<str:user_id>/', customer_admin_views.customer_detail, name='customer_detail'),
    path('manage-vehicles/<str:vehicle_id>/action/', customer_admin_views.vehicle_admin_action, name='vehicle_admin_action'),
    path('assets/<path:path>', asset_views.admin_asset, name='admin_asset'),
    path('generate-qr/', views.generate_qr, name='generate_qr'),
    path('generate-qr/otp/send/', views.generate_qr_otp_send, name='generate_qr_otp_send'),
    path('generate-qr/otp/resend/', views.generate_qr_otp_resend, name='generate_qr_otp_resend'),
    path('generate-qr/otp/verify/', views.generate_qr_otp_verify, name='generate_qr_otp_verify'),
    path('download-qr-pdf/', views.download_qr_pdf, name='download_qr_pdf'),
    path('register-user/', views.register_user, name='register_user'),
    path('manage-users/', views.manage_users, name='manage_users'),
    path('manage-vehicles/', views.manage_vehicles, name='manage_vehicles'),
    path(
        'manage-vehicles/<str:vehicle_id>/',
        views.manage_vehicle_detail,
        name='manage_vehicle_detail',
    ),
    path('manage-live-status/', views.manage_live_status, name='manage_live_status'),
    path('manage-daily-usage/', views.manage_daily_usage, name='manage_daily_usage'),
    # Referral management (read / analytics / export — writes via Cloud Functions)
    path('rewards/', wallet_views.manage_rewards, name='manage_rewards'),
    path('partners/', partner_views.manage_partners, name='manage_partners'),
    path('sales/', sales_views.sales_home, name='sales_home'),
    path('sales/lookup/<str:kind>/', sales_views.lookup, name='sales_lookup'),
    path('sales/alerts/', sales_views.alerts, name='sales_alerts'),
    path('sales/leads/add/', sales_views.lead_add, name='sales_lead_add'),
    path('sales/leads/<int:lead_id>/', sales_views.lead_detail, name='sales_lead'),
    path('sales/sales/add/', sales_views.sale_add, name='sales_sale_add'),
    path('sales/sales/<int:sale_id>/delete/', sales_views.sale_delete, name='sales_sale_delete'),
    path('sales/export/<str:kind>/', sales_views.export_csv, name='sales_export'),
    path('app-versions/', app_version_views.manage_app_versions, name='manage_app_versions'),
    path('firebase-usage/', firebase_usage_views.firebase_usage, name='firebase_usage'),
    path('app-versions/<str:platform>/publish/', app_version_views.publish_app_version, name='publish_app_version'),
    path('referrals/', referral_views.manage_referrals, name='manage_referrals'),
    path('referrals/table/', referral_views.referrals_table, name='referrals_table'),
    path('referrals/export/', referral_views.export_referrals_csv, name='export_referrals_csv'),
    path('referrals/<str:referral_id>/', referral_views.referral_detail, name='referral_detail'),
    path('referrers/<str:user_id>/', referral_views.referrer_history, name='referrer_history'),
    path('fleets/', fleet_views.manage_fleets, name='manage_fleets'),
    path('fleets/export/', fleet_views.export_fleets_csv, name='export_fleets_csv'),
    path('fleets/<str:fleet_id>/', fleet_views.manage_fleet_detail, name='manage_fleet_detail'),
    path('view-orders/', views.view_orders, name='view_orders'),
    path('view-payments/', views.view_payments, name='view_payments'),
    path('update_order_status/', views.update_order_status, name='update_order_status'),
    path('orders/delete/', order_delete_views.orders_delete, name='orders_delete'),
    path('export_orders_with_qr/', views.export_orders_with_qr, name='export_orders_with_qr'),
    path('logout/', views.admin_logout, name='admin_logout'),
    path('register-external-user/', views.external_user_registration, name='external_register'),
    path('scan/session/', scan_security_views.scan_session, name='scan_security_session'),
    path('scan/phone/send/', scan_security_views.phone_send, name='scan_security_phone_send'),
    path('scan/phone/verify/', scan_security_views.phone_verify, name='scan_security_phone_verify'),
    path('send-notification/<str:qr_id>/', views.check_id_enabled, name='check_id_enabled'),
    path('mp/<str:qr_id>/', views.multipurpose_qr_scan, name='multipurpose_qr_scan'),
    path('mp/<str:qr_id>/contact/', views.multipurpose_qr_contact, name='multipurpose_qr_contact'),
    path('mp/<str:qr_id>/otp/send/', views.multipurpose_otp_send, name='multipurpose_otp_send'),
    path('mp/<str:qr_id>/otp/resend/', views.multipurpose_otp_resend, name='multipurpose_otp_resend'),
    path('mp/<str:qr_id>/otp/verify/', views.multipurpose_otp_verify, name='multipurpose_otp_verify'),
    path(
        'api/public-lookup-vehicle/',
        views.public_lookup_vehicle,
        name='public_lookup_vehicle',
    ),
    path('activate-id/<str:qr_id>/', views.activate_id, name='activate_id'),
    path(
        'activate-id/<str:qr_id>/email/send/',
        views.activate_id_email_send,
        name='activate_id_email_send',
    ),
    path(
        'activate-id/<str:qr_id>/email/verify/',
        views.activate_id_email_verify,
        name='activate_id_email_verify',
    ),
    path(
        'activate-id/<str:qr_id>/otp/send/',
        views.activate_id_otp_send,
        name='activate_id_otp_send',
    ),
    path(
        'activate-id/<str:qr_id>/otp/resend/',
        views.activate_id_otp_resend,
        name='activate_id_otp_resend',
    ),
    path(
        'activate-id/<str:qr_id>/otp/verify/',
        views.activate_id_otp_verify,
        name='activate_id_otp_verify',
    ),
    path('send-notification-final/<str:qr_id>/', views.send_notification, name='send_notification'),
    path(
        'send-notification-final/<str:qr_id>/live-status/',
        views.send_notification_live_status,
        name='send_notification_live_status',
    ),
    path('send-feedback/', views.send_feedback, name='send_feedback'),
    path('send-feedback-notify/', views.send_feedback_notify, name='send_feedback_notify'),
    path('manage-qrs/', views.manage_qrs, name='manage_qrs'),
    path('manage-multipurpose-qrs/', manage_multipurpose_qrs, name='manage_multipurpose_qrs'),
    path(
        'manage-multipurpose-qrs/<str:qr_id>/',
        manage_multipurpose_qr,
        name='manage_multipurpose_qr',
    ),
    path(
        'manage-multipurpose-qrs/<str:qr_id>/delete/',
        delete_multipurpose_qr,
        name='delete_multipurpose_qr',
    ),
    path('manage-qrs/delete/<str:qr_id>/', views.delete_qr_code, name='delete_qr_code'),
    path('manage-qrs/bulk-delete/', views.bulk_delete_qr_codes, name='bulk_delete_qr_codes'),
    path('manage-qrs/unassign/<str:qr_id>/', views.unassign_qr_code, name='unassign_qr_code'),
    path('regenerate-qr/<str:qr_id>/', views.regenerate_qr, name='regenerate_qr'),
    # Add these new routes for QR assignment
    path('assign-qr/', views.assign_qr, name='assign_qr'),
    path('lookup-registered-user/', lookup_registered_user, name='lookup_registered_user'),
    path('assign-multipurpose-qr/', assign_multipurpose_qr, name='assign_multipurpose_qr'),
    path('get-user-vehicles/<str:user_id>/', views.get_user_vehicles, name='get_user_vehicles'),
    path('search-qr-codes/', views.search_qr_codes, name='search_qr_codes'),
    path('search-users/', views.search_users, name='search_users'),
    # Delete data URLs
    path('verify-delete-pin/', views.verify_delete_pin, name='verify_delete_pin'),
    path('delete-data/', views.delete_data, name='delete_data'),
    path('delete-collection/<str:collection_name>/', views.delete_collection, name='delete_collection'),
    path('delete-document/<str:collection_name>/<str:document_id>/', views.delete_document, name='delete_document'),
    path('bulk-delete/', views.bulk_delete, name='bulk_delete'),
    path('view-collection/<str:collection_name>/', views.view_collection, name='view_collection'),
    # Firebase Auth user management
    path('view-auth-users/', views.view_auth_users, name='view_auth_users'),
    path('delete-auth-user/<str:uid>/', views.delete_auth_user, name='delete_auth_user'),
    path('bulk-delete-auth-users/', views.bulk_delete_auth_users, name='bulk_delete_auth_users'),
    # Custom QR sticker designs (Generate QR)
    path('qr-designs/save/', qr_design_views.qr_design_save, name='qr_design_save'),
    path('qr-designs/<str:design_id>/update/', qr_design_views.qr_design_update, name='qr_design_update'),
    path('qr-designs/<str:design_id>/delete/', qr_design_views.qr_design_delete, name='qr_design_delete'),
    # Community post moderation (older 'Civic Sense' pages)
    path('civic-sense/', civic_sense_views.civic_sense_reports, name='civic_sense_reports'),
    path('civic-sense/<str:post_id>/', civic_sense_views.civic_sense_post, name='civic_sense_post'),
    path('civic-sense/<str:post_id>/moderate/', civic_sense_views.civic_sense_moderate, name='civic_sense_moderate'),
    # CivicSense: vehicle reports, awareness campaigns, Civic Points
    path('civic-reports/', civic_admin_views.civic_reports, name='civic_reports'),
    path('civic-reports/recount/', civic_admin_views.civic_stats_recount, name='civic_stats_recount'),
    path('civic-reports/<str:doc_id>/', civic_admin_views.civic_report_detail, name='civic_report_detail'),
    path('civic-reports/<str:doc_id>/status/', civic_admin_views.civic_report_status, name='civic_report_status'),
    path('civic-reports/<str:doc_id>/flag/', civic_admin_views.civic_report_flag, name='civic_report_flag'),
    path('civic-reports/<str:doc_id>/evidence/<int:index>/', civic_admin_views.civic_report_evidence, name='civic_report_evidence'),
    path('civic-awareness/', civic_admin_views.civic_awareness, name='civic_awareness'),
    path('civic-awareness/new/', civic_admin_views.civic_awareness_edit, name='civic_awareness_new'),
    path('civic-awareness/<str:campaign_id>/edit/', civic_admin_views.civic_awareness_edit, name='civic_awareness_edit'),
    path('civic-awareness/<str:campaign_id>/action/', civic_admin_views.civic_awareness_action, name='civic_awareness_action'),
    path('civic-points/', civic_admin_views.civic_points, name='civic_points'),
    path('civic-points/<str:uid>/', civic_admin_views.civic_member, name='civic_member'),
    path('civic-points/<str:uid>/action/', civic_admin_views.civic_member_action, name='civic_member_action'),
    # Ads management URLs
    path('manage-ads/', views.manage_ads, name='manage_ads'),
    path(
        'promotion-notification/',
        promotion_notification_views.manage_promotion_notification,
        name='manage_promotion_notification',
    ),
    path('add-ad/', views.add_ad, name='add_ad'),
    path('update-ad/', views.update_ad, name='update_ad'),
    path('delete-ad/', views.delete_ad, name='delete_ad'),
    path('api/active-ads/<str:ad_type>/', views.get_active_ads, name='get_active_ads'),
    # Website Buy Now / Razorpay checkout (mirrors mobile createOrder + verifyPayment)
    path('api/checkout/create-order/', checkout_views.checkout_create_order, name='checkout_create_order'),
    path('api/checkout/verify-payment/', checkout_views.checkout_verify_payment, name='checkout_verify_payment'),
    path('api/checkout/validate-coupon/', checkout_coupon_views.checkout_validate_coupon, name='checkout_validate_coupon'),
    path('manage-product-price/', checkout_coupon_views.manage_product_price, name='manage_product_price'),
    path('manage-checkout-coupons/', checkout_coupon_views.manage_checkout_coupons, name='manage_checkout_coupons'),
    path('manage-checkout-coupons/settings/save/', checkout_coupon_views.checkout_settings_save, name='checkout_settings_save'),
    path('manage-checkout-coupons/coupon/save/', checkout_coupon_views.checkout_coupon_save, name='checkout_coupon_save'),
    path('manage-checkout-coupons/coupon/delete/', checkout_coupon_views.checkout_coupon_delete, name='checkout_coupon_delete'),
    # Feedback URLs
    path('feedback/', views.feedback_page, name='feedback_page'),
    path('submit-feedback/', views.submit_feedback, name='submit_feedback'),
    path('api/approved-feedbacks/', views.approved_feedbacks_api, name='approved_feedbacks_api'),
    path('view-feedback/', views.view_feedback, name='view_feedback'),
    path('delete-feedback/<str:feedback_id>/', views.delete_feedback, name='delete_feedback'),
    path('bulk-delete-feedback/', views.bulk_delete_feedback, name='bulk_delete_feedback'),
    path('feedback-set-status/', views.feedback_set_status, name='feedback_set_status'),
    path('feedback-save/', views.feedback_save, name='feedback_save'),
    path('feedback-detail/<str:feedback_id>/', views.feedback_detail_api, name='feedback_detail_api'),

    # Archive (deletion webhook + unified UI + CSV export)
    path('api/archive-deleted-user/', views.archive_deleted_user_webhook, name='archive_deleted_user_webhook'),
    # Lost Mode ON → existing MSG91 vehicle-issue SMS to owner
    path(
        'api/lost-mode-enabled/',
        views.lost_mode_enabled_webhook,
        name='lost_mode_enabled_webhook',
    ),
    path('archived/data/', views.view_archived_data, name='view_archived_data'),
    path('archived/data/export/', views.export_archived_data_csv, name='export_archived_data_csv'),
    path('archived/user/<str:user_id>/delete/', views.delete_archived_user, name='delete_archived_user'),
    path('archived/vehicle/<str:vehicle_id>/delete/', views.delete_archived_vehicle, name='delete_archived_vehicle'),
    path('archived/bulk-delete/', views.bulk_delete_archived, name='bulk_delete_archived'),
    # Legacy redirects for backward compatibility
    path('archived/users/', views.view_archived_users, name='view_archived_users'),
    path('archived/vehicles/', views.view_archived_vehicles, name='view_archived_vehicles'),
    path('archived/users/export/', views.export_archived_users_csv, name='export_archived_users_csv'),
    path('archived/vehicles/export/', views.export_archived_vehicles_csv, name='export_archived_vehicles_csv'),
    # POST /admin/api/call/register (intent) then POST /admin/api/call (PBX webhook)
    path('', include('call_routing.urls')),
]
