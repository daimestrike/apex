from django.urls import path

from api import views

urlpatterns = [
    path("bootstrap/", views.bootstrap, name="api_v1_bootstrap"),
    # Auth & Profile
    path("auth/login/", views.auth_login, name="api_v1_login"),
    path("auth/register/", views.auth_register, name="api_v1_register"),
    path("auth/logout/", views.auth_logout, name="api_v1_logout"),
    path("auth/delete/", views.auth_delete, name="api_v1_account_delete"),
    path("profile/", views.profile, name="api_v1_profile"),
    path("addresses/", views.addresses, name="api_v1_addresses"),
    path("addresses/<int:pk>/", views.addresses, name="api_v1_address_detail"),
    # Cars reference
    path("cars/brands/", views.cars_brands, name="api_v1_cars_brands"),
    path("cars/models/", views.cars_models, name="api_v1_cars_models"),
    path("cars/bodies/", views.cars_bodies, name="api_v1_cars_bodies"),
    path("cars/search/", views.cars_search, name="api_v1_cars_search"),
    # Personal NFS Garage
    path("garage/", views.garage_home, name="api_v1_garage"),
    path("garage/cars/", views.garage_car_create, name="api_v1_garage_car_create"),
    path("garage/cars/<int:pk>/", views.garage_car_detail, name="api_v1_garage_car_detail"),
    path("garage/cars/<int:pk>/tuning/", views.garage_car_tuning, name="api_v1_garage_car_tuning"),
    path("garage/cars/<int:pk>/project/<int:product_id>/", views.garage_project_toggle, name="api_v1_garage_project_toggle"),
    path("garage/cars/<int:pk>/project/to-cart/", views.garage_project_to_cart, name="api_v1_garage_project_to_cart"),
    path("garage/cars/<int:pk>/project/send/", views.garage_project_send, name="api_v1_garage_project_send"),
    path("garage/cars/<int:pk>/log/", views.garage_log_add, name="api_v1_garage_log_add"),
    path("garage/cars/<int:pk>/log/<int:entry_id>/", views.garage_log_delete, name="api_v1_garage_log_delete"),
    # Catalog & Products
    path("categories/", views.categories_list, name="api_v1_categories"),
    path("catalog/", views.catalog_list, name="api_v1_catalog"),
    path("products/<slug:slug>/", views.product_detail, name="api_v1_product_detail"),
    # Cart, Checkout & Orders
    path("cart/", views.cart_view, name="api_v1_cart"),
    path("cart/items/", views.cart_add, name="api_v1_cart_add"),
    path("cart/items/<int:item_id>/", views.cart_item_detail, name="api_v1_cart_item"),
    path("checkout/", views.checkout_create, name="api_v1_checkout"),
    path("orders/", views.orders_list, name="api_v1_orders"),
    path("orders/<str:number>/", views.order_detail, name="api_v1_order_detail"),
    path("orders/<str:number>/pay/", views.order_pay, name="api_v1_order_pay"),
    # Leads / Requests & Partners
    path("leads/", views.leads_endpoint, name="api_v1_leads"),
    path("partners/", views.partner_apply, name="api_v1_partners"),
    # Push & Notifications
    path("push/register/", views.push_register, name="api_v1_push_register"),
    path("push/unregister/", views.push_unregister, name="api_v1_push_unregister"),
    path("push/test/", views.push_test, name="api_v1_push_test"),
    path("notifications/", views.notifications_list, name="api_v1_notifications"),
    path("notifications/read-all/", views.notifications_read_all, name="api_v1_notifications_read_all"),
    path("notifications/<int:pk>/read/", views.notification_read, name="api_v1_notification_read"),
]
