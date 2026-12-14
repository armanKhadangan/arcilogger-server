import { act, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import type { Me, PrivacyStatus } from '@/lib/api-types';
import { setLanguage } from '@/lib/i18n';
import { errorResponse, installFetch, jsonResponse, makeMe } from '@/test/api-mock';
import { renderApp } from '@/test/render';

/*
 * The KVKK notice dialog (spec 3.3, sales-readiness finding E3): with no organisation text stored
 * it shows the built-in draft with its "Taslak" badge, exactly as before; with the organisation's
 * own text (`privacy_notice.text_tr` / `text_en` of `GET /auth/me`) it shows that text, as plain
 * text in paragraphs, without the badge. Every text here is fictional.
 */

const DRAFT = 'Taslak — hukuk müşaviri onayı gerekir';
/** The first paragraph of the built-in draft (`privacy.body.data`). */
const BUILT_IN = /Bu raporlar kişisel veri içerir: IP ve MAC adresleri/;
const TEXT_TR =
  'Örnek A.Ş. çalışan aydınlatma metni, birinci paragraf.\n' +
  'Aynı paragrafın ikinci satırı.\n\n' +
  '<b>Kalın değil</b> **bu da değil** <script>alert(1)</script>\n\n\n' +
  'Üçüncü paragraf.';
const TEXT_EN = 'Örnek A.Ş. employee privacy notice, first paragraph.\n\nSecond paragraph.';

function notice(extra: Partial<PrivacyStatus> = {}): PrivacyStatus {
  return {
    version: '2026-1',
    accepted: false,
    required: true,
    text_tr: null,
    text_en: null,
    ...extra,
  };
}

function serve(me: Me) {
  return installFetch((request) => {
    if (request.path === '/api/v1/auth/me') return jsonResponse(200, me);
    if (request.path === '/api/v1/auth/privacy-notice')
      return jsonResponse(200, { ...me.privacy_notice, accepted: true });
    return errorResponse(404, 'not_found');
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  act(() => {
    setLanguage('tr');
  });
});

describe('KVKK notice dialog', () => {
  it('shows the built-in draft with its badge while no organisation text is stored', async () => {
    serve(makeMe('auditor', { privacy_notice: notice() }));
    renderApp('/search');
    const dialog = await screen.findByRole('dialog', { name: /KVKK bilgilendirmesi/ });
    expect(within(dialog).getByText(DRAFT)).toBeInTheDocument();
    expect(within(dialog).getByText(BUILT_IN)).toBeInTheDocument();
    expect(within(dialog).getByText('Bilgilendirme sürümü: 2026-1')).toBeInTheDocument();
  });

  it("shows the organisation's text as plain paragraphs, without the draft badge", async () => {
    const user = userEvent.setup();
    const calls = serve(makeMe('auditor', { privacy_notice: notice({ text_tr: TEXT_TR }) }));
    renderApp('/search');
    const dialog = await screen.findByRole('dialog', { name: /KVKK bilgilendirmesi/ });
    expect(within(dialog).queryByText(DRAFT)).not.toBeInTheDocument();
    expect(within(dialog).queryByText(BUILT_IN)).not.toBeInTheDocument();

    const text = within(dialog).getByRole('region', { name: 'Aydınlatma metni' });
    expect(text).toHaveAttribute('lang', 'tr');
    expect(text).toHaveAttribute('tabindex', '0'); // a long text scrolls with the keyboard too
    const paragraphs = text.querySelectorAll('p');
    expect([...paragraphs].map((item) => item.textContent)).toEqual([
      'Örnek A.Ş. çalışan aydınlatma metni, birinci paragraf.\nAynı paragrafın ikinci satırı.',
      '<b>Kalın değil</b> **bu da değil** <script>alert(1)</script>',
      'Üçüncü paragraf.',
    ]);
    // Never interpreted as markup: no element comes from the stored text.
    expect(text.querySelector('b, strong, script')).toBeNull();
    expect(within(dialog).getByText('Bilgilendirme sürümü: 2026-1')).toBeInTheDocument();

    await user.click(within(dialog).getByRole('checkbox', { name: /okudum ve anladım/ }));
    await user.click(within(dialog).getByRole('button', { name: 'Onaylıyorum' }));
    const accepted = calls.find((call) => call.path === '/api/v1/auth/privacy-notice');
    expect(accepted?.body).toEqual({ version: '2026-1' });
  });

  it('shows the English text in English, and the Turkish one when there is none', async () => {
    act(() => {
      setLanguage('en');
    });
    serve(makeMe('auditor', { privacy_notice: notice({ text_tr: TEXT_TR, text_en: TEXT_EN }) }));
    const first = renderApp('/search');
    let dialog = await screen.findByRole('dialog', { name: /KVKK privacy notice/ });
    let text = within(dialog).getByRole('region', { name: 'Privacy notice text' });
    expect(text).toHaveAttribute('lang', 'en');
    expect(text).toHaveTextContent('employee privacy notice');
    expect(text).not.toHaveTextContent('aydınlatma metni');
    expect(within(dialog).queryByText(/Draft/)).not.toBeInTheDocument();
    first.unmount();
    vi.unstubAllGlobals();

    serve(makeMe('auditor', { privacy_notice: notice({ text_tr: TEXT_TR }) }));
    renderApp('/search');
    dialog = await screen.findByRole('dialog', { name: /KVKK privacy notice/ });
    text = within(dialog).getByRole('region', { name: 'Privacy notice text' });
    expect(text).toHaveAttribute('lang', 'tr'); // the Turkish text, marked as Turkish
    expect(text).toHaveTextContent('çalışan aydınlatma metni');
  });
});
