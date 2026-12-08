import { describe, expect, test } from "@rstest/core";

import {
  findSuggestionTemplatePlaceholder,
  moveSuggestionTemplatePlaceholder,
  SuggestionTemplateEditHistory,
} from "@/core/suggestions/placeholders";

describe("findSuggestionTemplatePlaceholder", () => {
  test("finds Chinese [主题] and returns correct range", () => {
    const result = findSuggestionTemplatePlaceholder(
      "深入浅出的研究一下[主题]，并总结发现。",
    );
    expect(result).toEqual({ start: 9, end: 13 });
  });

  test("finds English [topic] and returns correct range", () => {
    const result = findSuggestionTemplatePlaceholder(
      "Write a blog post about the latest trends on [topic]",
    );
    expect(result).toEqual({ start: 45, end: 52 });
  });

  test("finds Chinese [来源] placeholder", () => {
    const result =
      findSuggestionTemplatePlaceholder("从[来源]收集数据并创建报告。");
    expect(result).not.toBeNull();
  });

  test("finds English [source] placeholder", () => {
    const result = findSuggestionTemplatePlaceholder(
      "Collect data from [source] and create a report.",
    );
    expect(result).not.toBeNull();
  });

  test("returns null for normal text without brackets", () => {
    expect(
      findSuggestionTemplatePlaceholder("研究一下2025年最流行的Python框架"),
    ).toBeNull();
  });

  test("returns null for text with unrelated brackets", () => {
    expect(
      findSuggestionTemplatePlaceholder("check [this link] for details"),
    ).toBeNull();
  });

  test("returns null for empty text", () => {
    expect(findSuggestionTemplatePlaceholder("")).toBeNull();
  });

  test("detects placeholder case-insensitively for English", () => {
    expect(
      findSuggestionTemplatePlaceholder("Research [Topic] deeply"),
    ).not.toBeNull();
    expect(
      findSuggestionTemplatePlaceholder("Research [TOPIC] deeply"),
    ).not.toBeNull();
  });
});

describe("moveSuggestionTemplatePlaceholder", () => {
  test("clears an identical replacement only when it covers the full field", () => {
    const draft = "Research [topic].";
    const placeholder = { start: 9, end: 16, text: "[topic]" };

    expect(
      moveSuggestionTemplatePlaceholder(placeholder, draft, draft, {
        start: 15,
        end: 16,
      }),
    ).toEqual(placeholder);
    expect(
      moveSuggestionTemplatePlaceholder(placeholder, draft, draft, {
        start: 9,
        end: 16,
      }),
    ).toBeUndefined();
  });

  test("keeps the field when an overlapping edit changes only following punctuation", () => {
    const placeholder = { start: 9, end: 16, text: "[topic]" };

    expect(
      moveSuggestionTemplatePlaceholder(
        placeholder,
        "Research [topic], please.",
        "Research [topic]: please.",
        { start: 15, end: 17 },
      ),
    ).toEqual(placeholder);
  });

  test("moves the field when an overlapping edit changes the length of its prefix", () => {
    const placeholder = { start: 9, end: 16, text: "[topic]" };

    expect(
      moveSuggestionTemplatePlaceholder(
        placeholder,
        "Research [topic].",
        "Research — [topic].",
        { start: 8, end: 10 },
      ),
    ).toEqual({ ...placeholder, start: 11, end: 18 });
  });

  test("clears the marker when a partial edit changes the tracked field", () => {
    const placeholder = { start: 9, end: 16, text: "[topic]" };

    expect(
      moveSuggestionTemplatePlaceholder(
        placeholder,
        "Research [topic], and mention [topic].",
        "Research [topics]: and mention [topic].",
        { start: 15, end: 17 },
      ),
    ).toBeUndefined();
  });

  test("keeps track of the original when identical text is inserted beside it", () => {
    const before = "Research [topic].";
    const after = "Research [topic][topic].";
    const placeholder = { start: 9, end: 16, text: "[topic]" };

    expect(
      moveSuggestionTemplatePlaceholder(placeholder, before, after, {
        start: 9,
        end: 9,
      }),
    ).toEqual({ ...placeholder, start: 16, end: 23 });
    expect(
      moveSuggestionTemplatePlaceholder(placeholder, before, after, {
        start: 16,
        end: 16,
      }),
    ).toEqual(placeholder);
    expect(
      moveSuggestionTemplatePlaceholder(placeholder, after, before, {
        start: 9,
        end: 16,
      }),
    ).toBeUndefined();
  });
});

describe("SuggestionTemplateEditHistory", () => {
  const field = { start: 9, end: 16, text: "[topic]" };
  const original = "Research [topic], please.";
  const shortened = "Research [topi please.";
  const restored = "Research [topic]: please.";
  const deletion = { start: 14, end: 17 };

  test("restores the marker after typing the missing part and punctuation in the same span", () => {
    const history = new SuggestionTemplateEditHistory(original);
    expect(
      history.record(shortened, field, { selectionBefore: deletion }),
    ).toBeUndefined();
    expect(
      history.record("Research [topic please.", undefined, {
        selectionBefore: { start: 14, end: 14 },
      }),
    ).toBeUndefined();
    expect(
      history.record(restored, undefined, {
        selectionBefore: { start: 15, end: 15 },
      }),
    ).toEqual(field);
    expect(history.restore(shortened, true)).toEqual({
      placeholder: undefined,
    });
    expect(history.restore(restored, false)).toEqual({ placeholder: field });
  });

  test("allows replacing the remaining field with literal bracketed text", () => {
    const history = new SuggestionTemplateEditHistory(original);
    expect(
      history.record(shortened, field, { selectionBefore: deletion }),
    ).toBeUndefined();
    expect(
      history.record(restored, undefined, {
        selectionBefore: { start: 9, end: 14 },
      }),
    ).toBeUndefined();
  });

  test("distinguishes an undo of a whole replacement from an undo of a suffix", () => {
    const caret = { start: field.end, end: field.end };
    const withSuffix = "Research [topic] details, please.";
    const history = new SuggestionTemplateEditHistory(original);
    expect(
      history.record(original, field, {
        selectionBefore: field,
        selectionAfter: caret,
      }),
    ).toBeUndefined();
    expect(
      history.record(withSuffix, undefined, { selectionBefore: caret }),
    ).toBeUndefined();

    expect(history.restore(original, true, field)).toEqual({
      placeholder: field,
    });
    expect(history.restore(withSuffix, false)).toEqual({
      placeholder: undefined,
    });
    expect(history.restore(original, true, caret)).toEqual({
      placeholder: undefined,
    });
  });

  test("allows a literal drop after the original drag has ended", () => {
    const history = new SuggestionTemplateEditHistory(original);
    const withoutField = "Research , please.";
    expect(
      history.record(withoutField, field, {
        inputType: "deleteByDrag",
        selectionBefore: field,
      }),
    ).toBeUndefined();
    history.endDrag();
    expect(
      history.record(withoutField + field.text, undefined, {
        inputType: "insertFromDrop",
      }),
    ).toBeUndefined();
  });

  test.each([
    ["unchanged spacing", "", ""],
    ["a space removed by smart delete", " ", ""],
    ["a space added by smart insert", "", " "],
  ])(
    "moves the field next to an identical literal with %s",
    (_, removedSpace, insertedSpace) => {
      const withLiteral = `${original} ${field.text}`;
      const history = new SuggestionTemplateEditHistory(withLiteral);
      const withoutField = withLiteral.replace(removedSpace + field.text, "");
      const dropStart = withoutField.indexOf(field.text);
      const insertion = insertedSpace + field.text;
      const dropEnd = dropStart + insertion.length;
      expect(
        history.record(withoutField, field, {
          inputType: "deleteByDrag",
          selectionBefore: field,
        }),
      ).toBeUndefined();
      const dropped =
        withoutField.slice(0, dropStart) +
        insertion +
        withoutField.slice(dropStart);
      expect(
        history.record(dropped, undefined, {
          inputType: "insertFromDrop",
          selectionAfter: { start: dropStart, end: dropEnd },
        }),
      ).toEqual({
        start: dropStart + insertedSpace.length,
        end: dropEnd,
        text: field.text,
      });
    },
  );
});
