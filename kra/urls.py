from django.urls import path

from . import views

urlpatterns = [
    path('config/', views.config),
    path('invoices/', views.invoice_list),
    path('invoices/<int:pk>/retry/', views.invoice_retry),
    path('logs/', views.log_list),
    path('webhooks/<str:secret>/', views.webhook),
    path('cron/transmit/', views.cron_transmit),
]
