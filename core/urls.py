from django.urls import path
from . import views

urlpatterns = [
    path('', views.index, name='index'),
    path('register/', views.register, name='register'),
    path('dashboard/', views.dashboard, name='dashboard'),
    path('load-sample/', views.load_sample, name='load_sample'),
    path('upload-csv/', views.upload_csv, name='upload_csv'),
    path('finalize-upload/', views.finalize_upload, name='finalize_upload'),
    path('clear-dashboard/', views.clear_dashboard, name='clear_dashboard'),
    path('legal/', views.legal, name='legal'),
    path('api/generate-deep-dive/', views.generate_deep_dive, name='generate_deep_dive'),
]