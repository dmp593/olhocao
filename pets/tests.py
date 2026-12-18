from datetime import date

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.utils import translation

from hotel.tests.factories import create_account, create_pet
from pets.models import Pet, PetSpecies


class DogFormTests(TestCase):
    def setUp(self):
        self.customer = create_account()
        self.client.force_login(self.customer.user)

    def test_form_does_not_require_species_configuration(self):
        response = self.client.get(reverse("pets:create"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="species"')
        self.assertContains(response, "Select sex")
        self.assertNotContains(response, "- Select an option -")

    def test_create_default_is_localized_and_edit_keeps_saved_identity_for_both_roles(self):
        dog = create_pet(self.customer)
        dog.breed = "Mixed Breed"
        dog.save(update_fields=("breed",))
        staff = create_account(username="dog-form-operator", staff=True)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "pt"

        for account in (self.customer, staff):
            with self.subTest(staff=account.user.is_staff):
                self.client.force_login(account.user)
                create = self.client.get(reverse("pets:create"))
                self.assertEqual(str(create.context["form"]["breed"].value()), "Sem raça definida")
                self.assertEqual("owner" in create.context["form"].fields, account.user.is_staff)
                self.assertContains(create, "Selecione o sexo")
                self.assertNotContains(create, "O nome do animal de estimação")
                self.assertContains(create, 'aria-describedby="id_medication_helptext"')
                self.assertContains(create, 'id="id_medication_helptext"')

                edit = self.client.get(reverse("pets:update", args=[dog.pk]))
                self.assertEqual(edit.context["form"]["breed"].value(), "Mixed Breed")
                self.assertContains(edit, f'value="{dog.birthdate.isoformat()}"')

    def test_english_create_default_remains_mixed_breed(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "en"
        response = self.client.get(reverse("pets:create"))
        self.assertEqual(str(response.context["form"]["breed"].value()), "Mixed Breed")

    def test_creating_a_dog_assigns_seeded_dog_species(self):
        response = self.client.post(
            reverse("pets:create"),
            {
                "name": "Suki",
                "breed": "Mixed Breed",
                "gender": "F",
                "birthdate": date(2020, 1, 2),
                "microship_number": "",
                "height_cm": "",
                "weight_kg": "",
                "is_sterilized": True,
                "is_vaccinated": True,
                "medication": "",
                "allergies": "",
                "notes": "",
            },
        )

        self.assertRedirects(response, reverse("pets:list"))
        dog = Pet.objects.get(name="Suki")
        self.assertEqual(dog.species.name_en, "Dog")
        self.assertTrue(dog.species.is_active)

    def test_missing_dog_species_is_recreated_safely(self):
        PetSpecies.objects.all().delete()
        species_ids = set()
        for language, name in (("pt", "Luna"), ("en", "Rex")):
            with self.subTest(language=language), translation.override(language):
                self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = language
                response = self.client.post(
                    reverse("pets:create"),
                    {
                        "name": name,
                        "breed": "Labrador",
                        "gender": "F",
                        "birthdate": date(2021, 2, 3),
                    },
                )
                self.assertRedirects(response, reverse("pets:list"))
                species = Pet.objects.get(name=name).species
                self.assertEqual(species.name_en, "Dog")
                self.assertEqual(species.name_pt, "Cão")
                species_ids.add(species.pk)

        self.assertEqual(len(species_ids), 1)
        self.assertEqual(PetSpecies.objects.count(), 1)

    def test_create_pet_factory_reuses_the_seeded_species_in_both_languages(self):
        species = PetSpecies.objects.get(name_en="Dog")
        species_count = PetSpecies.objects.count()

        for language in ("pt", "en"):
            with self.subTest(language=language), translation.override(language):
                self.assertEqual(create_pet(self.customer).species_id, species.pk)

        self.assertEqual(PetSpecies.objects.count(), species_count)
