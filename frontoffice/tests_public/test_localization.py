from django.test import SimpleTestCase
from django.utils.translation import gettext, override


class PortugueseLocalizationTests(SimpleTestCase):
    def test_hotel_and_django_choice_placeholder_are_localized(self):
        with override("pt"):
            self.assertEqual(gettext("Dog hotel"), "Hotel canino")
            self.assertEqual(gettext("- Select an option -"), "— Selecione uma opção —")
            self.assertEqual(gettext("Choose image"), "Escolher imagem")

    def test_payment_and_refund_messages_are_localized(self):
        with override("pt"):
            self.assertEqual(
                gettext("The payment is being prepared. Please try again shortly."),
                "O pagamento está a ser preparado. Tente novamente dentro de momentos.",
            )
            self.assertEqual(gettext("Confirm refund"), "Confirmar reembolso")
