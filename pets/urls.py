from django.urls import path

from . import views

app_name = "pets"


urlpatterns = [
    path("", views.PetListView.as_view(), name="list"),
    path("add/", views.PetCreateView.as_view(), name="create"),
    path("<int:pk>/", views.PetDetailView.as_view(), name="detail"),
    path("<int:pk>/photo/", views.PetPhotoView.as_view(), name="photo"),
    path("<int:pk>/edit/", views.PetUpdateView.as_view(), name="update"),
    path("<int:pk>/delete/", views.PetDeleteView.as_view(), name="delete"),
    path("<int:pk>/restore/", views.PetRestoreView.as_view(), name="restore"),
]
