import { expect, type Page } from '@playwright/test';
import type { ActionExtra, UiAction } from './types';

const DEFAULT_TIMEOUT_MS = 3000;

function extraOf(action: UiAction): ActionExtra {
  return action.extra ?? {};
}

/**
 * 执行 UI 自动化动作列表（与 Python PlaywrightRunner 导出语义一致）。
 * 生成用例仅含 intent 时 selector 可能缺失，会回退到 body。
 */
export async function runUiActions(page: Page, actions: UiAction[]): Promise<void> {
  for (const act of actions) {
    const type = act.type;
    const selector = act.selector || 'body';
    const value = act.value ?? '';
    const extra = extraOf(act);

    switch (type) {
      case 'goto': {
        const url = value || extra.url || selector;
        await page.goto(url, { waitUntil: 'networkidle', timeout: DEFAULT_TIMEOUT_MS });
        break;
      }
      case 'wait': {
        if ((extra.mode || 'duration') === 'duration') {
          const unit = (extra.unit || 'seconds').toLowerCase();
          const durationMs =
            unit.startsWith('milli') || unit === 'ms'
              ? Number(value || 0)
              : Number(value || 0) * 1000;
          await page.waitForTimeout(durationMs);
          break;
        }
        const waitText = value || extra.text || '';
        const waitTimeout = Number(extra.timeout_ms || 10000);
        if ((extra.condition || 'appear') === 'disappear') {
          await page.waitForFunction(
            (text) =>
              !(
                document.body &&
                document.body.innerText &&
                document.body.innerText.includes(text)
              ),
            waitText,
            { timeout: waitTimeout },
          );
        } else {
          await page.waitForFunction(
            (text) =>
              !!(
                document.body &&
                document.body.innerText &&
                document.body.innerText.includes(text)
              ),
            waitText,
            { timeout: waitTimeout },
          );
        }
        break;
      }
      case 'click':
        await page.waitForSelector(selector, { state: 'attached', timeout: DEFAULT_TIMEOUT_MS });
        await page.click(selector, { timeout: DEFAULT_TIMEOUT_MS });
        break;
      case 'fill':
        await page.waitForSelector(selector, { state: 'attached', timeout: DEFAULT_TIMEOUT_MS });
        await page.fill(selector, value);
        break;
      case 'press': {
        const key = value || extra.key || 'Enter';
        if (selector && selector !== 'body') {
          await page.waitForSelector(selector, { state: 'attached', timeout: DEFAULT_TIMEOUT_MS });
          await page.locator(selector).first().press(String(key), { timeout: DEFAULT_TIMEOUT_MS });
        } else {
          await page.keyboard.press(String(key));
        }
        break;
      }
      case 'upload': {
        await page.waitForSelector(selector, { state: 'attached', timeout: DEFAULT_TIMEOUT_MS });
        const fileRef = extra.inputs?.file?.ref || extra.file_ref || extra.ref;
        if (!fileRef) {
          throw new Error('上传动作缺少文件引用（需要 extra.inputs.file.ref 或 extra.file_ref）');
        }
        const filePath = `${fileRef}`;
        await page.locator(selector).setInputFiles(filePath);
        break;
      }
      case 'assert_text': {
        await page.waitForSelector(selector, { timeout: DEFAULT_TIMEOUT_MS });
        const text = await page.innerText(selector);
        expect(text).toContain(value);
        break;
      }
      case 'assert_count': {
        const expected = parseInt(String(extra.count ?? value), 10);
        const actual = (await page.locator(selector).all()).length;
        const op = String(extra.operator ?? 'eq').toLowerCase();
        switch (op) {
          case 'gte':
            expect(actual).toBeGreaterThanOrEqual(expected);
            break;
          case 'lte':
            expect(actual).toBeLessThanOrEqual(expected);
            break;
          case 'gt':
            expect(actual).toBeGreaterThan(expected);
            break;
          case 'lt':
            expect(actual).toBeLessThan(expected);
            break;
          default:
            expect(actual).toBe(expected);
            break;
        }
        break;
      }
      case 'assert_table': {
        await page.waitForSelector(selector, { timeout: DEFAULT_TIMEOUT_MS });
        const table = page.locator(selector);
        const tableText = (await table.allInnerTexts()).join('\n');
        if (value) {
          expect(tableText).toContain(value);
        }
        for (const col of extra.columns ?? []) {
          expect(tableText).toContain(col);
        }
        break;
      }
      case 'assert': {
        const html = (await page.content()).toLowerCase();
        expect(html).toContain((value || '').toLowerCase());
        break;
      }
      default:
        throw new Error(`未知动作类型: ${type}`);
    }
  }
}
