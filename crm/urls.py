from django.urls import path

from crm import views, views_catalog as cat, views_garage

app_name = "crm"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("search/", views.search, name="search"),
    path("orders/", views.orders, name="orders"),
    path("orders/new/", views.order_create, name="order_create"),
    path("orders/<int:pk>/", views.order_detail, name="order"),
    path("leads/", views.leads, name="leads"),
    path("leads/new/", views.lead_create, name="lead_create"),
    path("leads/<int:pk>/", views.lead_detail, name="lead"),
    path("clients/", views.clients, name="clients"),
    path("clients/new/", views.client_create, name="client_create"),
    path("clients/<int:pk>/", views.client_detail, name="client"),
    path("projects/", views_garage.projects, name="projects"),
    path("projects/<int:pk>/lead/", views_garage.project_to_lead, name="project_lead"),
    path("partners/", views.partners, name="partners"),
    path("partners/<int:pk>/", views.partner_detail, name="partner"),
    path("outbox/", views.outbox, name="outbox"),
    path("analytics/", views.analytics, name="analytics"),
    path("audit/", views.audit_log, name="audit"),
    path("staff/", views.staff, name="staff"),
    path("staff/new/", views.staff_edit, name="staff_new"),
    path("staff/<int:pk>/", views.staff_edit, name="staff_edit"),
    path("products/", cat.products, name="products"),
    path("products/new/", cat.product_edit, name="product_new"),
    path("products/<int:pk>/", cat.product_edit, name="product_edit"),
    path("cars/", cat.cars_index, name="cars"),
    path("cars/brand/<int:pk>/", cat.car_brand, name="car_brand"),
    path("cars/model/<int:pk>/", cat.car_model, name="car_model"),
    path("sale/", cat.sale_list, name="sale"),
    path("sale/new/", cat.sale_edit, name="sale_new"),
    path("sale/<int:pk>/", cat.sale_edit, name="sale_edit"),
    path("import/", cat.import_view, name="import"),
    path("settings/", cat.shop_settings, name="settings"),
    path("discount/", cat.discount_rule, name="discount"),
    path("ref/<str:kind>/", cat.simple_list, name="simple"),
    path("ref/<str:kind>/new/", cat.simple_edit, name="simple_new"),
    path("ref/<str:kind>/<int:pk>/", cat.simple_edit, name="simple_edit"),
]
