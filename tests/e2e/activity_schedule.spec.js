const { test, expect } = require('@playwright/test');

const DAYCARE = 'ATL · jardim e brincadeira';
const PLAN = 'Pack de 5 dias de ATL';
const TIMED_TRAINING = 'Treino · atenção e chamada';

async function signIn(page, username, password, baseURL, { staff = false } = {}) {
  await page.context().addCookies([{ name: 'django_language', value: 'pt', url: baseURL }]);
  await page.goto('/accounts/login/');
  await page.locator('#id_username').fill(username);
  await page.locator('#id_password').fill(password);
  await page.locator('form').filter({ has: page.locator('#id_username') }).locator('button[type=submit]').click();
  await expect(page).toHaveURL(new URL(staff ? '/backoffice/' : '/accounts/', baseURL).href);
  if (!staff) {
    await page.locator('.ui-portal-nav').getByRole('link', { name: 'Planos e sessões', exact: true }).click();
  }
}

function planCard(page, name) {
  return page.getByRole('article').filter({ has: page.getByRole('heading', { name, exact: true }) });
}

function chooseSessionType(page, title) {
  return page.getByRole('link', { name: new RegExp(`^(Escolher dia|Ver horários disponíveis).*${title}`) });
}

function availableDays(page) {
  return page.locator('#activity-calendar a.activity-calendar-available');
}

function timeChoices(page) {
  return page.locator('#schedule-times').getByRole('link', { name: /^Escolher este horário/ });
}

async function checkCalendarReflow(page, baseURL) {
  await page.setViewportSize({ width: 320, height: 900 });
  for (const language of ['en', 'pt']) {
    await page.context().addCookies([{ name: 'django_language', value: language, url: baseURL }]);
    await page.reload();
    await page.evaluate(async () => {
      document.documentElement.style.fontSize = '200%';
      await document.fonts.ready;
    });
    const problems = await page.locator('#activity-calendar').evaluate(calendar => {
      const problems = [];
      if (document.documentElement.scrollWidth > innerWidth + 1) problems.push('page overflow');
      const headingsAndDates = calendar.querySelectorAll('td time, th [aria-hidden=true]');
      for (const item of headingsAndDates) {
        if (!item.getClientRects().length) continue;
        const text = document.createRange();
        text.selectNodeContents(item);
        const [box, ...rest] = text.getClientRects();
        const cell = item.closest('td, th').getBoundingClientRect();
        if (rest.length || box.left < cell.left - 1 || box.right > cell.right + 1) {
          problems.push(item.textContent.trim());
        }
      }
      const month = calendar.querySelector('#schedule-calendar-month').firstChild;
      for (const word of month.textContent.matchAll(/\S+/g)) {
        const text = document.createRange();
        text.setStart(month, word.index);
        text.setEnd(month, word.index + word[0].length);
        if (text.getClientRects().length > 1) problems.push(word[0]);
      }
      return problems;
    });
    expect(problems, language).toEqual([]);
  }
  await page.evaluate(() => { document.documentElement.style.fontSize = ''; });
  await page.setViewportSize({ width: 390, height: 900 });
}

test.use({ viewport: { width: 390, height: 900 }, locale: 'pt-PT', timezoneId: 'Europe/Lisbon' });

test('Pingo books and cancels a daycare day from the monthly calendar with his existing pack', async ({ page, browser, baseURL }) => {
  test.skip(process.env.EXPECT_RICH_DEMO !== '1', 'Requires the isolated daily demo dataset');

  await signIn(page, 'demo-tiago', 'demo-tutor-password', baseURL);
  const pack = planCard(page, PLAN);
  await expect(pack).toContainText('Pingo');
  await expect(pack.getByText('5 dias de ATL por usar', { exact: true })).toBeVisible();
  await pack.getByRole('link', { name: 'Reservar uma sessão' }).click();
  const packId = new URL(page.url()).searchParams.get('entitlement');
  expect(packId).toBeTruthy();
  await expect(page.getByRole('heading', { name: DAYCARE, level: 2, exact: true })).toHaveCount(1);
  await expect(page.getByRole('heading', { name: /^Treino/, level: 2 })).toHaveCount(0);
  await chooseSessionType(page, DAYCARE).click();
  expect(new URL(page.url()).hash).toBe('#schedule-choice');
  await expect(page.locator('#schedule-choice')).toHaveAttribute('aria-describedby', 'schedule-plan-context');
  await expect(page.locator('#schedule-trainer-heading')).toBeInViewport();
  await expect(availableDays(page).first()).toBeInViewport();

  const monthHeading = page.locator('#schedule-calendar-month');
  const currentMonth = await monthHeading.innerText();
  await expect(page.locator('#activity-calendar').getByRole('table')).toBeVisible();
  await checkCalendarReflow(page, baseURL);
  const trainers = page.locator('[aria-labelledby="schedule-trainer-heading"]');
  await expect(trainers.getByRole('link', { name: 'Marta Exemplo' })).toBeVisible();
  const manuel = trainers.getByRole('link', { name: 'Manuel Exemplo' });
  await manuel.click();
  await expect(manuel).toHaveAttribute('aria-current', 'true');
  const trainerId = new URL(page.url()).searchParams.get('trainer');
  expect(trainerId).toBeTruthy();
  await expect(monthHeading).toHaveText(currentMonth);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(391);

  const next = page.getByRole('link', { name: 'Mês seguinte', exact: true });
  const previous = page.getByRole('link', { name: 'Mês anterior', exact: true });
  await next.click();
  await expect(monthHeading).not.toHaveText(currentMonth);
  const nextMonth = new URL(page.url()).searchParams.get('month');
  expect(nextMonth).toMatch(/^\d{4}-\d{2}$/);
  await expect(manuel).toHaveAttribute('aria-current', 'true');
  expect(new URL(page.url()).searchParams.get('entitlement')).toBe(packId);
  await previous.click();
  await expect(monthHeading).toHaveText(currentMonth);
  await next.click();

  const minimumDate = new Date(Date.now() + 4 * 24 * 60 * 60 * 1000).toISOString().slice(0, 10);
  const dates = await availableDays(page).locator('time').evaluateAll((days) => days.map((day) => day.dateTime));
  const choiceDate = dates.find((date) => date >= minimumDate);
  expect(choiceDate).toBeTruthy();
  const day = availableDays(page).filter({ has: page.locator(`time[datetime="${choiceDate}"]`) });
  await day.click();
  await expect(day).toHaveAttribute('aria-current', 'date');
  await expect(page.locator('#schedule-times')).toContainText('Manuel Exemplo');
  await expect(timeChoices(page)).toHaveCount(1);
  await expect(timeChoices(page)).toHaveAccessibleName(/08:00.*15:00/);
  await timeChoices(page).click();

  const confirm = page.getByRole('button', { name: 'Confirmar reserva', exact: true });
  await expect(page.getByRole('heading', { name: 'Rever a reserva', level: 1 })).toBeVisible();
  await expect(page.locator('main')).toContainText('Manuel Exemplo');
  await expect(page.locator('main')).toContainText('Pingo');
  await expect(page.locator('main').locator(`time[datetime="${choiceDate}"]`)).toBeVisible();
  await expect(page.locator('input[type="hidden"][name="entitlement"]')).toHaveValue(packId);
  await expect(page.locator('select[name="entitlement"]')).toHaveCount(0);
  await page.getByRole('link', { name: 'Voltar à agenda', exact: true }).click();
  await expect(day).toHaveAttribute('aria-current', 'date');
  await expect(manuel).toHaveAttribute('aria-current', 'true');
  expect(new URL(page.url()).searchParams.get('month')).toBe(nextMonth);
  expect(new URL(page.url()).searchParams.get('entitlement')).toBe(packId);
  await timeChoices(page).click();
  await confirm.click();
  await expect(page).toHaveURL(new URL('/activities/my/', baseURL).href);
  await expect(pack.getByText('4 dias de ATL por usar', { exact: true })).toBeVisible();
  const booked = page.locator('[aria-labelledby="upcoming-sessions-heading"] li').filter({
    has: page.getByRole('heading', { name: `${DAYCARE} · Pingo`, exact: true }),
  });
  await expect(booked.locator(`time[datetime="${choiceDate}"]`)).toBeVisible();
  await expect(booked).toContainText('Manuel Exemplo');
  await booked.getByRole('link', { name: 'Cancelar reserva', exact: true }).click();
  await expect(page.getByText('Se cancelar agora, 1 dia volta ao saldo do seu plano.', { exact: true })).toBeVisible();
  await page.getByRole('button', { name: 'Confirmar cancelamento', exact: true }).click();
  await expect(page).toHaveURL(new URL('/activities/my/', baseURL).href);
  await expect(pack.getByText('5 dias de ATL por usar', { exact: true })).toBeVisible();
  await expect(booked.getByRole('link', { name: 'Cancelar reserva', exact: true })).toHaveCount(0);

  const trainingContext = await browser.newContext({ baseURL, locale: 'pt-PT' });
  let incompatible;
  try {
    const trainingPage = await trainingContext.newPage();
    await signIn(trainingPage, 'e2e-customer', 'test-password-123', baseURL);
    await planCard(trainingPage, 'Mensalidade de treino').getByRole('link', { name: 'Reservar uma sessão' }).click();
    await chooseSessionType(trainingPage, TIMED_TRAINING).click();
    await availableDays(trainingPage).first().click();
    incompatible = new URL(await timeChoices(trainingPage).first().getAttribute('href'), baseURL);
  } finally {
    await trainingContext.close();
  }
  incompatible.searchParams.set('entitlement', packId);
  await page.goto(incompatible.href);
  await expect(page.getByRole('heading', { name: 'Rever a reserva', level: 1 })).toBeVisible();
  await expect(page.locator('main .ui-alert-warning')).toContainText('Esta sessão já não está disponível.');
  await expect(page.getByRole('link', { name: 'Ver horários disponíveis', exact: true })).toBeVisible();
  await expect(page.locator('select[name="entitlement"]')).toHaveCount(0);
  await expect(confirm).toHaveCount(0);
});

test('a session published by Marta loses its only place when Pingo books and regains it on cancellation', async ({ page, browser, baseURL }) => {
  test.skip(process.env.EXPECT_RICH_DEMO !== '1', 'Requires the isolated daily demo dataset');

  const title = 'ATL · jogos de olfato';
  const sessionDate = await page.evaluate(() => {
    const sunday = new Date();
    sunday.setDate(sunday.getDate() + 49 + (7 - sunday.getDay()) % 7);
    const month = String(sunday.getMonth() + 1).padStart(2, '0');
    const day = String(sunday.getDate()).padStart(2, '0');
    return `${sunday.getFullYear()}-${month}-${day}`;
  });
  const staffContext = await browser.newContext({
    baseURL, locale: 'pt-PT', timezoneId: 'Europe/Lisbon', viewport: { width: 1440, height: 900 },
  });
  try {
    const management = await staffContext.newPage();
    await signIn(management, 'e2e-operator', 'e2e-operator-password', baseURL, { staff: true });
    await management.getByRole('navigation', { name: 'Navegação da gestão' })
      .getByRole('link', { name: 'Agenda', exact: true }).click();
    await management.getByRole('link', { name: 'Criar uma sessão', exact: true }).click();

    const form = management.locator('form[data-schedule-form]');
    await form.locator('#id_title').fill(title);
    const [serviceId] = await form.locator('#id_catalog_type').selectOption({ label: 'ATL ao ar livre' });
    await form.getByRole('checkbox', { name: 'Marta Exemplo', exact: true }).check();
    await form.locator('#id_starts_at').fill(`${sessionDate}T09:00`);
    await form.locator('#id_ends_at').fill(`${sessionDate}T17:00`);
    await form.locator('#id_capacity').fill('1');
    await form.getByRole('button', { name: 'Agendar sessão', exact: true }).click();
    await expect(management).toHaveURL(url => url.pathname === '/backoffice/activities/calendar/');
    const staffSlot = management.locator('.management-calendar-slot').filter({ hasText: title });
    await expect(staffSlot).toBeInViewport();
    await expect(staffSlot).toContainText('Sem inscritos · 1 vaga');
    await expect(staffSlot).toContainText('Ver sessão');

    await signIn(page, 'demo-tiago', 'demo-tutor-password', baseURL);
    const pack = planCard(page, PLAN);
    await pack.getByRole('link', { name: 'Reservar uma sessão' }).click();
    const planSchedule = page.url();
    const sessionChoice = chooseSessionType(page, title);
    await sessionChoice.click();
    const day = availableDays(page).filter({ has: page.locator(`time[datetime="${sessionDate}"]`) });
    await day.click();
    await expect(page.locator('#schedule-times')).toContainText('Marta Exemplo');
    await timeChoices(page).click();
    await expect(page.locator('main')).toContainText('Pingo');
    await page.getByRole('button', { name: 'Confirmar reserva', exact: true }).click();
    await expect(pack.getByText('4 dias de ATL por usar', { exact: true })).toBeVisible();

    await page.goto(planSchedule);
    await expect(sessionChoice).toHaveCount(0);
    const filteredCalendar = new URL(management.url());
    filteredCalendar.searchParams.set('service', serviceId);
    await management.goto(filteredCalendar.href);
    await expect(staffSlot).toContainText('1 inscrito · Lotado');
    await staffSlot.click();
    const roster = management.getByRole('region', { name: 'Inscritos (1)' });
    const participant = roster.locator('.management-participant-row');
    const sessionReturn = new URL(management.url());
    sessionReturn.searchParams.set('next', `${filteredCalendar.pathname}${filteredCalendar.search}${filteredCalendar.hash}`);
    sessionReturn.hash = await participant.getAttribute('id');
    const relativeSessionReturn = `${sessionReturn.pathname}${sessionReturn.search}${sessionReturn.hash}`;
    for (const profile of [
      roster.getByRole('link', { name: /^Pingo/ }),
      roster.getByRole('link', { name: 'Tiago Exemplo', exact: true }),
    ]) {
      await profile.click();
      await expect(management).toHaveURL(url => url.searchParams.get('next') === relativeSessionReturn);
      await management.getByRole('link', { name: 'Voltar à sessão', exact: true }).click();
      await expect(management).toHaveURL(sessionReturn.href);
      await expect(participant).toBeInViewport();
    }
    await management.getByRole('link', { name: 'Voltar', exact: true }).click();
    await expect(management).toHaveURL(filteredCalendar.href);
    await expect(staffSlot).toContainText('1 inscrito · Lotado');

    await page.locator('.ui-portal-nav').getByRole('link', { name: 'Planos e sessões', exact: true }).click();
    const reservation = page.locator('[aria-labelledby="upcoming-sessions-heading"] li').filter({
      has: page.getByRole('heading', { name: `${title} · Pingo`, exact: true }),
    });
    await reservation.getByRole('link', { name: 'Cancelar reserva', exact: true }).click();
    await page.getByRole('button', { name: 'Confirmar cancelamento', exact: true }).click();
    await expect(pack.getByText('5 dias de ATL por usar', { exact: true })).toBeVisible();
    await page.goto(planSchedule);
    await expect(sessionChoice).toBeVisible();
    await management.reload();
    await expect(staffSlot).toContainText('Sem inscritos · 1 vaga');
    await staffSlot.click();
    await expect(management.getByRole('region', { name: 'Inscritos (0)' })).toBeVisible();
    const cancelled = management.locator('details').filter({ hasText: 'Reservas canceladas' });
    await cancelled.locator('summary').click();
    await expect(cancelled).toContainText('Pingo');
    await expect(cancelled).toContainText('Tiago Exemplo');
  } finally {
    await staffContext.close();
  }
});
