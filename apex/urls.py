from django.conf import settings
from django.conf.urls.static import static
from django.contrib.auth import views as auth_views
from django.contrib.sitemaps.views import sitemap
from django.templatetags.static import static as static_url
from django.urls import include, path
from django.views.generic import RedirectView

from cars import views as cars_views
from catalog import views as catalog_views
from core import views as core_views
from crm import views_public as crm_public
from customers import views as customer_views
from orders import views as order_views

urlpatterns = [
    path("", catalog_views.home, name="home"),
    # пять основных разделов
    path("parts/", catalog_views.catalog, name="parts"),
    path("parts/c/<slug:category_slug>/", catalog_views.catalog, name="parts_category"),
    path("bodykit/", catalog_views.bodykit, name="bodykit"),
    path("bodykit/c/<slug:category_slug>/", catalog_views.bodykit, name="bodykit_category"),
    path("sale/", catalog_views.sale, name="sale"),
    path("partners/", crm_public.partners, name="partners"),
    path("about/", core_views.about, name="about"),
    # служебные страницы
    path("search/", catalog_views.search_view, name="search"),
    path("search/suggest/", catalog_views.search_suggest, name="search_suggest"),
    path("product/<slug:slug>/", catalog_views.product_detail, name="product"),
    path("car/", catalog_views.car_picker, name="car_picker"),
    path("car/select/", catalog_views.select_car, name="select_car"),
    path("podbor/", crm_public.lead_form, name="lead_form"),
    path("delivery/", core_views.delivery, name="delivery"),
    path("returns/", core_views.returns, name="returns"),
    path("privacy/", core_views.privacy, name="privacy"),
    path("consent/", core_views.pd_consent, name="pd_consent"),
    path("city/", core_views.city_select, name="city"),
    path("city/resolve/", core_views.city_resolve, name="city_resolve"),
    path("api/cars/", cars_views.api_options, name="api_cars"),
    path("api/cars/version/<int:pk>/", cars_views.api_version, name="api_car_version"),
    # Мобильный REST API v1 (iOS-приложение APEX)
    path("api/v1/", include("api.urls")),
    # корзина, заказ, оплата
    path("cart/", order_views.cart_view, name="cart"),
    path("cart/add/<int:product_id>/", order_views.cart_add, name="cart_add"),
    path("cart/item/<int:item_id>/", order_views.cart_update, name="cart_update"),
    path("checkout/", order_views.checkout, name="checkout"),
    path("order/<str:number>/", order_views.order_detail, name="order_detail"),
    path("order/<str:number>/pay/", order_views.order_pay, name="order_pay"),
    path("pay/mock/<str:external_id>/", order_views.mock_provider, name="mock_provider"),
    path("payments/webhook/", order_views.payment_webhook, name="payment_webhook"),
    # личный кабинет
    path("account/login/", customer_views.ApexLoginView.as_view(), name="login"),
    path("account/logout/", auth_views.LogoutView.as_view(next_page="home"), name="logout"),
    path("account/register/", customer_views.register, name="register"),
    path("account/confirm/<str:token>/", customer_views.confirm_email, name="confirm_email"),
    path("account/confirm-resend/", customer_views.resend_confirmation, name="confirm_resend"),
    path("account/password-reset/", auth_views.PasswordResetView.as_view(
        template_name="customers/password_reset.html", email_template_name="customers/password_reset_email.txt",
        success_url="/account/password-reset/sent/"), name="password_reset"),
    path("account/password-reset/sent/", auth_views.PasswordResetDoneView.as_view(
        template_name="customers/password_reset_sent.html"), name="password_reset_done"),
    path("account/reset/<uidb64>/<token>/", auth_views.PasswordResetConfirmView.as_view(
        template_name="customers/password_reset_confirm.html", success_url="/account/reset/done/"),
        name="password_reset_confirm"),
    path("account/reset/done/", auth_views.PasswordResetCompleteView.as_view(
        template_name="customers/password_reset_done.html"), name="password_reset_complete"),
    path("account/", customer_views.account, name="account"),
    path("account/profile/", customer_views.profile_update, name="profile_update"),
    path("account/link-orders/", customer_views.link_guest_orders, name="link_guest_orders"),
    path("account/orders/", customer_views.account_orders, name="account_orders"),
    path("account/orders/<str:number>/", customer_views.account_order, name="account_order"),
    path("account/address/new/", customer_views.address_edit, name="address_new"),
    path("account/address/<int:pk>/", customer_views.address_edit, name="address_edit"),
    path("account/garage/", customer_views.garage, name="garage"),
    path("account/garage/add/", customer_views.garage_edit, name="garage_add"),
    path("account/garage/<int:pk>/", customer_views.garage_edit, name="garage_edit"),
    path("account/garage/<int:pk>/delete/", customer_views.garage_delete, name="garage_delete"),
    path("account/garage/<int:pk>/select/", customer_views.garage_select, name="garage_select"),
    path("account/garage/<int:pk>/project/<int:product_id>/", customer_views.project_toggle, name="project_toggle"),
    path("account/garage/<int:pk>/project/cart/", customer_views.project_to_cart, name="project_to_cart"),
    path("account/garage/<int:pk>/project/send/", customer_views.project_send, name="project_send"),
    path("account/garage/<int:pk>/log/", customer_views.car_log_add, name="car_log_add"),
    path("account/garage/<int:pk>/log/<int:entry_id>/delete/", customer_views.car_log_delete, name="car_log_delete"),
    path("account/notifications/", customer_views.notifications, name="notifications"),
    path("account/notifications/<int:pk>/", customer_views.notification_open, name="notification_open"),
    # CRM
    path("crm/", include("crm.urls")),
    # индексация
    path("robots.txt", core_views.robots, name="robots"),
    path("favicon.ico", RedirectView.as_view(url=static_url("img/favicon.svg"), permanent=True)),
    path("healthz", core_views.healthz, name="healthz"),
    path("sitemap.xml", sitemap, {"sitemaps": core_views.SITEMAPS}, name="sitemap"),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

handler404 = "core.views.handler404"
