import "../../labmon/overview.css";
import { createApiClient } from "./api/client";
import { mountLogSmoke } from "./entries/v2-log-smoke";

const root = document.getElementById("dev-root");
if (root) {
  const client = createApiClient({ baseUrl: "/" });
  const handle = mountLogSmoke(
    root,
    {
      t: (key) => key,
      lang: () => "zh-CN",
      nav: (href) => {
        window.location.hash = href;
      },
    },
    { title: "labmon V2 dev preview" },
  );

  void client.getRecords({ cats_only: "1" }).then((res) => {
    if (res.ok && res.status === 200 && res.data.views) {
      handle.update({ count: res.data.views.all ?? 0 });
    }
  });
}
