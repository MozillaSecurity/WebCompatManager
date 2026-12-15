import { expect, test } from "vitest";
import { mount } from "@vue/test-utils";
import ReportPreviewRow from "../src/components/Buckets/ReportPreviewRow.vue";

const report = {
  reported_at: "2026-12-14T12:00:00Z",
  url: "https://example.com/",
  comments: "page does not load",
  details: {},
  os: "Linux",
};

const detail = (wrapper) => wrapper.find(".ml-validity-col small").text();

test("shows the category when there is one", () => {
  const wrapper = mount(ReportPreviewRow, {
    props: {
      report: {
        ...report,
        ml_valid_probability: 0.02,
        ml_category: "invalid_harmful_site",
      },
    },
  });
  expect(detail(wrapper)).toBe("harmful site");
});

test("shows the confidence when there is no category", () => {
  const wrapper = mount(ReportPreviewRow, {
    props: {
      report: { ...report, ml_valid_probability: 0.7, ml_category: null },
    },
  });
  expect(detail(wrapper)).toBe("70.0%");
});
