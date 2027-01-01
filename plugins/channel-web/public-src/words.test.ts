import { describe, expect, it } from 'vitest';

import { mountPageRoot } from '@/page-root.test-support';
import { fillToken, replyText } from '@/words';

describe('replyText', () => {
  it("draws the page's text of a code, its marks filled in one pass", () => {
    mountPageRoot({}, { too_long: '{subject} is over the limit.' });

    expect(replyText('too_long', { subject: 'Your {subject} $& note' })).toBe(
      'Your {subject} $& note is over the limit.',
    );
    expect(replyText('wrong_site')).toBe('This chat only works on the site it belongs to.');
  });

  it("takes off the blank an empty value leaves at the text's end", () => {
    mountPageRoot({}, { answer_rejected_final: 'Closed. {reason}' });

    expect(replyText('answer_rejected_final', { reason: '' })).toBe('Closed.');
  });

  it("counts by the rules of the text's own language", () => {
    const forms = {
      one: '{max} файл',
      few: '{max} файла',
      many: '{max} файлов',
      other: '{max} файла!',
    };
    mountPageRoot({}, { attachments_limit: forms }, 'ru');

    expect([1, 3, 5, 21].map((max) => replyText('attachments_limit', { max }))).toEqual([
      '1 файл',
      '3 файла',
      '5 файлов',
      '21 файл',
    ]);
  });

  it('counts by `other` where the text has no form for the number', () => {
    mountPageRoot({}, { attachments_limit: { other: 'bis {max}' } }, 'de');

    expect(replyText('attachments_limit', { max: 1 })).toBe('bis 1');
  });

  it('reads the attribute once per page', () => {
    const root = mountPageRoot({}, { busy: 'Please wait a moment.' });
    expect(replyText('busy')).toBe('Please wait a moment.');
    root.dataset.words = JSON.stringify({});

    expect(replyText('busy')).toBe('Please wait a moment.');
  });

  it('throws where the page carries no text for it, never a text of its own', () => {
    const root = mountPageRoot();
    delete root.dataset.words;
    expect(() => replyText('busy')).toThrow('carries no data-words');

    mountPageRoot().dataset.words = '{}';
    expect(() => replyText('busy')).toThrow('carries no reply busy');

    mountPageRoot();
    expect(() => replyText('too_long')).toThrow('the reply too_long was given no subject');
    expect(() => replyText('attachments_limit')).toThrow('was given no count');

    document.getElementById('root')?.remove();
    expect(() => replyText('busy')).toThrow('has no #root element');
  });
});

describe('fillToken', () => {
  it('fills every token with a plain split/join, never a pattern replace', () => {
    expect(fillToken('{reason} / {reason}', 'reason', '$& and $1')).toBe('$& and $1 / $& and $1');
  });

  it('leaves a sentence without the token as it is', () => {
    expect(fillToken('Not accepted.', 'reason', 'too late')).toBe('Not accepted.');
  });
});
