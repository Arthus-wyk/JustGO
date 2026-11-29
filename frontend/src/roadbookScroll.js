/**
 * 沉浸式旅行路书（Scrollytelling & Parallax）纯计算辅助模块：
 * 负责滚动进度归一化、视差参数计算、摄影背景候选筛选与当前章节/站点判定。
 */
import { apiUrl } from "./apiUrl.js";

const PHOTO_PRIORITY = {
  attraction: 0,
  hotel: 1,
  hotel_anchor: 1,
  hotel_arrival: 1,
  food: 2,
};

/**
 * 将数值钳制到 [0, 1] 区间，非法值返回 0。
 * @param {number} value 原始数值
 * @returns {number} 位于 [0, 1] 的比例值
 */
export function clamp01(value) {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(1, value));
}

/**
 * 计算首屏 Hero 区域的离场滚动进度（0 表示处于页首，1 表示完整滚出首屏）。
 * @param {number} scrollY 当前纵向滚动距离（像素）
 * @param {number} heroHeight Hero 区域高度（像素）
 * @returns {number} [0, 1] 进度值
 */
export function computeHeroProgress(scrollY, heroHeight) {
  if (!Number.isFinite(heroHeight) || heroHeight <= 0) return 0;
  return clamp01(scrollY / heroHeight);
}

/**
 * 计算章节元素穿越视口的滚动进度（0 表示刚进入视口底部，1 表示刚离开视口顶部）。
 * @param {number} rectTop 元素距视口顶部距离
 * @param {number} rectHeight 元素高度
 * @param {number} viewportHeight 视口高度
 * @returns {number} [0, 1] 穿越进度
 */
export function computeSectionProgress(rectTop, rectHeight, viewportHeight) {
  const span = viewportHeight + rectHeight;
  if (!Number.isFinite(span) || span <= 0) return 0;
  return clamp01((viewportHeight - rectTop) / span);
}

/**
 * 按景点 > 住宿 > 餐饮的视觉优先级从行程项中提取可用于大幅摄影背景的图片地址候选链。
 * 每个 POI 优先尝试后端实景补图接口，再降级到持久化的高德图片链接，自动去重。
 *
 * @param {Array<object>} items 行程项列表（单天或全程）
 * @returns {string[]} 去重后的候选图片 URL 列表
 */
export function pickPhotoCandidates(items = []) {
  const ordered = [...(items || [])]
    .filter((item) => item?.place && (item.place.place_id || item.place.amap_photo_url))
    .sort((a, b) => (PHOTO_PRIORITY[a.category] ?? 9) - (PHOTO_PRIORITY[b.category] ?? 9));

  const urls = [];
  const seen = new Set();
  const pushUrl = (url) => {
    if (typeof url === "string" && url.trim() && !seen.has(url)) {
      seen.add(url);
      urls.push(url);
    }
  };

  for (const item of ordered) {
    if (item.place?.place_id) {
      pushUrl(apiUrl(`/api/maps/place-photos/${encodeURIComponent(item.place.place_id)}`));
    }
    if (item.place?.amap_photo_url) {
      pushUrl(item.place.amap_photo_url);
    }
  }
  return urls;
}

/**
 * 根据各区块当前距视口顶部的位置，选出此刻处于阅读基准线上方最近（或距基准线最近）的活动区块标识。
 *
 * @param {Array<{ id: string | number, top: number, bottom?: number }>} entries 区块位置快照（按页面从上到下排列）
 * @param {number} anchorY 视口阅读基准线 Y 坐标（像素）
 * @returns {string | number | null} 当前激活的区块标识
 */
export function pickActiveAnchor(entries = [], anchorY = 180) {
  if (!entries.length) return null;
  let active = entries[0].id;
  for (const entry of entries) {
    if (entry.top <= anchorY) {
      active = entry.id;
    } else {
      break;
    }
  }
  return active;
}

/**
 * 计算按日期偏移后的 YYYY-MM-DD 日期文本。
 * @param {string} startDate 行程起始日期
 * @param {number} day 第几天（从 1 开始）
 * @returns {string} 格式化后的日期字符串
 */
export function formatRoadbookDate(startDate, day) {
  if (!startDate || !Number.isInteger(Number(day)) || Number(day) < 1) return "待计算";
  const date = new Date(`${startDate}T00:00:00Z`);
  if (Number.isNaN(date.getTime())) return "待计算";
  date.setUTCDate(date.getUTCDate() + Number(day) - 1);
  return date.toISOString().slice(0, 10);
}
