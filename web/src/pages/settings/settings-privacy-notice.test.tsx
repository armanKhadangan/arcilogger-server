import { act, fireEvent, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';

import { setLanguage } from '@/lib/i18n';
import type { SettingGroup, SettingOut, SettingsOut } from '@/lib/settings-types';
import { errorResponse, installFetch, jsonResponse, makeMe } from '@/test/api-mock';
import { renderApp } from '@/test/render';

import { fromDraft, NOTICE_TEXT_KEYS, NOTICE_TEXT_MAX } from './setting-values';

/*
 * Ayarlar → Uygulama ayarları → "Oturum, parola ve gizlilik": the organisation's own KVKK notice
 * text (sales-readiness finding E3). The two texts are multi-line plain text; a text and a new
 * notice version go out in one save; the server's refusals (no new version, a used version) are
 * shown at their fields, also for "Varsayılana dön". Every text here is fictional.
 */

beforeAll(async () => {
  await import('@/pages/settings/application-page');
}, 120_000);

const TR = 'privacy.notice_text_tr';
const EN = 'privacy.notice_text_en';
const VERSION = 'privacy.notice_version';

function setting(key: string, value: string, extra: Partial<SettingOut> = {}): SettingOut {
  return {
    key,
    value,
    default: key === VERSION ? '1' : '',
    is_default: true,
    type: 'string',
    min: null,
    max: null,
    reauth: true,
    locked: false,
    label_tr: `Etiket ${key}`,
    label_en: `Label ${key}`,
    help_tr: `Yardım ${key}`,
    help_en: `Help ${key}`,
    updated_by: null,
    updated_at: null,
    ...extra,
  };
}

function groups(text = ''): SettingGroup[] {
  return [
    {
      id: 'security',
      label_tr: 'Oturum, parola ve gizlilik',
      label_en: 'Sessions, passwords and privacy',
      settings: [
        setting(VERSION, '1'),
        setting(TR, text, text ? { is_default: false, updated_by: 'tolga' } : {}),
        setting(EN, ''),
      ],
    },
  ];
}

function serve(
  patch: (body: unknown) => Response = () => jsonResponse(200, { changed: [], unchanged: [] }),
  stored = '',
) {
  return installFetch((request) => {
    if (request.path === '/api/v1/auth/me') return jsonResponse(200, makeMe('admin'));
    if (request.path === '/api/v1/settings' && request.method === 'GET')
      return jsonResponse(200, { groups: groups(stored) } satisfies SettingsOut);
    if (request.path === '/api/v1/settings' && request.method === 'PATCH')
      return patch(request.body);
    if (request.path === `/api/v1/settings/${TR}/reset`)
      return errorResponse(422, 'setting_invalid', {
        details: [
          {
            key: TR,
            code: 'setting_notice_version_required',
            message_tr: 'Sürümü de değiştirin (TR).',
            message_en: 'Change the version too (EN).',
          },
        ],
      });
    return errorResponse(404, 'not_found');
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  act(() => {
    setLanguage('tr');
  });
});

describe('the KVKK notice text in the settings', () => {
  it('edits both texts as multi-line plain text', async () => {
    serve();
    renderApp('/settings/application');
    for (const key of [TR, EN]) {
      const field = await screen.findByTestId(`setting-${key}`);
      const box = within(field).getByRole('textbox');
      expect(box.tagName).toBe('TEXTAREA');
      expect(box).not.toHaveClass('font-mono');
      expect(field).toHaveTextContent(`0 / ${NOTICE_TEXT_MAX} karakter`);
    }
    // The version stays a one-line field.
    expect(within(screen.getByTestId(`setting-${VERSION}`)).getByRole('textbox').tagName).toBe(
      'INPUT',
    );
  });

  it('saves the text with a new version in one change, line ends as \\n', async () => {
    const user = userEvent.setup();
    const bodies: unknown[] = [];
    serve((body) => {
      bodies.push(body);
      return jsonResponse(200, { changed: [], unchanged: [] });
    });
    renderApp('/settings/application');
    const text = within(await screen.findByTestId(`setting-${TR}`)).getByRole('textbox');
    fireEvent.change(text, { target: { value: '  Birinci paragraf.\r\n\r\nİkinci paragraf.  ' } });
    const version = within(screen.getByTestId(`setting-${VERSION}`)).getByRole('textbox');
    await user.clear(version);
    await user.type(version, '2026-1');
    expect(screen.getByTestId(`setting-${TR}`)).toHaveTextContent(
      `35 / ${NOTICE_TEXT_MAX} karakter`,
    );
    await user.click(screen.getByRole('button', { name: 'Kaydet' }));
    expect(bodies).toEqual([
      {
        changes: [
          { key: VERSION, old: '1', value: '2026-1' },
          { key: TR, old: '', value: 'Birinci paragraf.\n\nİkinci paragraf.' },
        ],
      },
    ]);
  });

  it("shows the server's refusal at the text and stops a text that is too long", async () => {
    const user = userEvent.setup();
    const calls = serve(() =>
      errorResponse(422, 'setting_invalid', {
        details: [
          {
            key: TR,
            code: 'setting_notice_version_required',
            message_tr: 'Metin değiştiğinde sürümü de değiştirin.',
            message_en: 'Change the version with the text.',
          },
        ],
      }),
    );
    renderApp('/settings/application');
    const field = await screen.findByTestId(`setting-${TR}`);
    const text = within(field).getByRole('textbox');
    fireEvent.change(text, { target: { value: 'Yeni metin.' } });
    await user.click(screen.getByRole('button', { name: 'Kaydet' }));
    expect(
      await within(field).findByText('Metin değiştiğinde sürümü de değiştirin.'),
    ).toBeInTheDocument();
    expect(text).toHaveAttribute('aria-invalid', 'true');

    fireEvent.change(text, { target: { value: 'x'.repeat(NOTICE_TEXT_MAX + 1) } });
    const patches = calls.filter((call) => call.method === 'PATCH').length;
    await user.click(screen.getByRole('button', { name: 'Kaydet' }));
    expect(
      await within(field).findByText(`En çok ${NOTICE_TEXT_MAX} karakter girilebilir.`),
    ).toBeInTheDocument();
    expect(calls.filter((call) => call.method === 'PATCH')).toHaveLength(patches);
  });

  it('shows why "Varsayılana dön" was refused at the text', async () => {
    const user = userEvent.setup();
    serve(undefined, 'Örnek A.Ş. onaylı metin.');
    renderApp('/settings/application');
    const field = await screen.findByTestId(`setting-${TR}`);
    await user.click(within(field).getByRole('button', { name: 'Varsayılana dön' }));
    expect(await within(field).findByText('Sürümü de değiştirin (TR).')).toBeInTheDocument();
  });
});

describe('fromDraft of a notice text', () => {
  it('keeps the text as plain text, trimmed, with \\n line ends', () => {
    for (const key of NOTICE_TEXT_KEYS) {
      const base = { key, type: 'string' as const, min: null, max: null };
      expect(fromDraft(base, ' A\r\nB\rC <b>x</b> ')).toEqual({ value: 'A\nB\nC <b>x</b>' });
      expect(fromDraft(base, 'x'.repeat(NOTICE_TEXT_MAX))).toEqual({
        value: 'x'.repeat(NOTICE_TEXT_MAX),
      });
      expect(fromDraft(base, 'x'.repeat(NOTICE_TEXT_MAX + 1))).toEqual({
        error: 'settings.application.errors.textTooLong',
        params: { max: NOTICE_TEXT_MAX },
      });
    }
  });
});
