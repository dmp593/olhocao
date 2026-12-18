const { test, expect } = require('@playwright/test');

const subscriptionName = 'Treino duas vezes por semana';
const actionGuide = 'O que faz cada ação';
const actionHelp = [
  ['Bloquear acesso operacional', 'O bloqueio não interrompe as cobranças previstas.'],
  ['Suspender subscrição', 'Após confirmação da Easypay, as cobranças recorrentes ficam suspensas'],
  ['Repetir documentos em falta', 'Volta a tentar emitir, no TOConline, os recibos em falta de pagamentos já confirmados. Não volta a cobrar ao cliente.'],
];

test.beforeEach(async ({ page, context, baseURL }) => {
  const origin = new URL(baseURL).origin;
  await context.route('**/*', (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const readOnly = ['GET', 'HEAD'].includes(request.method());
    if (url.origin === origin && (readOnly || url.pathname === '/accounts/login/')) {
      return route.continue();
    }
    return route.abort();
  });
  await context.addCookies([{ name: 'django_language', value: 'pt', url: origin }]);
  await page.goto('/accounts/login/');
  await page.locator('input[name=username]').fill('e2e-operator');
  await page.locator('input[name=password]').fill('e2e-operator-password');
  await page.getByRole('button', { name: 'Iniciar sessão' }).click();
});

async function openSubscriptionManagement(page) {
  await page.goto('/backoffice/subscriptions/');
  const subscription = page.getByRole('row').filter({ hasText: subscriptionName });
  await subscription.getByRole('link', { name: 'Gerir subscrição', exact: true }).click();
  await expect(page.getByRole('heading', { name: subscriptionName })).toBeVisible();
  return page.getByRole('complementary', { name: 'Gerir subscrição' });
}

test('payment alert guidance opens and closes with the keyboard', async ({ page }) => {
  await page.goto('/backoffice/payments/?type=hotel&state=attention');
  const paymentUrl = page.url();
  const row = page.getByRole('listitem').filter({
    has: page.getByText('Ligação de pagamento ativa numa reserva cancelada', { exact: true }),
  });
  const summary = row.locator('summary').filter({ hasText: 'O que fazer?' });
  const help = row.getByText(/Verifique-a na Easypay e não a envie ao cliente/);

  await expect(help).toBeHidden();
  await row.getByRole('link', { name: /^Rever/ }).focus();
  await page.keyboard.press('Tab');
  await expect(summary).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(help).toBeVisible();
  await page.keyboard.press('Space');
  await expect(help).toBeHidden();
  await expect(page).toHaveURL(paymentUrl);
});

test('management explains the selected action in Portuguese before any change', async ({ page }) => {
  const management = await openSubscriptionManagement(page);
  const action = management.getByRole('combobox', { name: 'Ação' });
  const help = management.getByRole('status');

  await expect(action).toHaveValue('');
  await expect(action.locator('option:checked')).toHaveText('Escolha uma ação');
  await expect(help).toHaveText('Consulte o efeito da ação antes de a aplicar.');
  await expect(management.getByText(actionGuide, { exact: true })).toBeHidden();
  for (const [label, explanation] of actionHelp) {
    await action.selectOption({ label });
    await expect(help).toContainText(explanation);
  }
});

test.describe('with JavaScript disabled', () => {
  test.use({ javaScriptEnabled: false });

  test('the subscription action guide remains readable', async ({ page }) => {
    const management = await openSubscriptionManagement(page);
    await management.getByText(actionGuide, { exact: true }).click();
    for (const [, explanation] of actionHelp) {
      await expect(management.getByText(explanation, { exact: false })).toBeVisible();
    }
  });
});
