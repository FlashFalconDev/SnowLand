import React, {useContext, useEffect, useMemo, useState} from 'react';
import {useLocation} from 'react-router-dom';
import {useSiteContent} from '../../hooks/useSiteContent';
import {gtmLivePage, gtmPreviewPage, publicTrackingPage, siteTracking, trackingConfig} from '../../utils/siteTracking';
import SiteLink, {SiteBasePathContext} from './SiteLink';
import {useSiteLocale} from '../../contexts/SiteLocale';

export default function SiteTracking() {
  const {t} = useSiteLocale();
  const basePath = useContext(SiteBasePathContext);
  const location = useLocation();
  const gtmMode = typeof __SNOWLAND_GTM_PREVIEW__ !== 'undefined' && __SNOWLAND_GTM_PREVIEW__ ? 'preview'
    : typeof __SNOWLAND_GTM_LIVE__ !== 'undefined' && __SNOWLAND_GTM_LIVE__ ? 'live' : '';
  const previewScope = Boolean(gtmMode) &&
    basePath === '/snowland' && window.location.origin === 'https://snowland.tw';
  const {items, isLoading, error} = useSiteContent('site.tracking', {contentType: 'setting', limit: 1, uniqueTracking: previewScope});
  const preview = previewScope && !isLoading && !error;
  const pendingPreview = previewScope && isLoading && !error;
  const config = useMemo(() => trackingConfig(items[0], preview && gtmMode), [items, preview, gtmMode]);
  const [open, setOpen] = useState(false);
  const [choice, setChoice] = useState({analytics: false, marketing: false});
  const [withdrawal, setWithdrawal] = useState();
  const [notice, setNotice] = useState('');
  const [refreshNeeded, setRefreshNeeded] = useState(false);
  const [lastPreview, setLastPreview] = useState(null);
  const retainedPreview = lastPreview?.base === basePath ? lastPreview.config : null;
  const preferenceConfig = config || (pendingPreview ? retainedPreview : null);
  useEffect(() => {
    setNotice('');
    const stored = siteTracking.configure(config, basePath, setNotice, () => setRefreshNeeded(true), {
      pendingPreview,
      onPreviewChoice: value => {
        setChoice(value || {analytics: false, marketing: false});
        setWithdrawal(siteTracking.liveWithdrawal());
        if (!value) setOpen(true);
      },
    });
    setChoice(stored || {analytics: false, marketing: false});
    if (config?.live) setWithdrawal(siteTracking.liveWithdrawal());
    const samePreference = retainedPreview && (pendingPreview && !config ||
      config?.gtmPreview && config.settingIdentity === retainedPreview.settingIdentity);
    setOpen(previous => samePreference ? previous || !stored : Boolean(config && !stored));
    if (config?.gtmPreview) setLastPreview({base: basePath, config});
    else if (!pendingPreview || config) setLastPreview(null);
  }, [config, basePath, pendingPreview]);
  useEffect(() => () => siteTracking.disposePreview(), [basePath]);
  useEffect(() => { siteTracking.page(); }, [location.pathname, location.search, location.hash]);
  const preferencePage = preferenceConfig?.live ? gtmLivePage : gtmPreviewPage;
  const showPreferences = Boolean(preferenceConfig && (preferenceConfig.gtmPreview ? preferencePage(window.location, basePath) : publicTrackingPage(window.location.href, basePath, window.location.origin)));
  if (!showPreferences && !refreshNeeded) return null;
  const save = value => { if (siteTracking.save(value, {fingerprint: preferenceConfig.fingerprint, settingIdentity: preferenceConfig.settingIdentity, base: basePath, withdrawal})) {if (!preferenceConfig.gtmPreview) setChoice(value); setOpen(false);} };
  return <aside aria-label={t("隱私偏好")} className="fixed bottom-3 left-3 right-3 z-[80] text-sm text-slate-800 sm:left-auto sm:w-[420px]">
    {!showPreferences ? null : !open ? <button type="button" onClick={() => setOpen(true)} className="ml-auto block min-h-11 rounded-xl border border-slate-300 bg-white px-4 shadow-lg">{t("隱私設定")}</button> :
      <section aria-labelledby="tracking-preferences-title" className="max-h-[75vh] space-y-3 overflow-y-auto rounded-2xl border border-slate-200 bg-white p-5 shadow-xl">
        <h2 id="tracking-preferences-title" className="text-lg font-bold">{t("選擇網站分析偏好")}</h2>
        <p className="leading-6">{preferenceConfig.live ? t("不同意也能正常使用。兩項都同意後，才會在首頁載入 Google 代碼管理工具，啟用 Google 網站分析與 Meta 行銷追蹤；任一項未同意就不載入。平台會接收 IP、瀏覽器及網頁網址等資訊。") : preferenceConfig.gtmPreview ? t("測試專用：同意 Google 後，僅在首頁載入隔離的模擬容器，不會送出追蹤資料。不同意也能正常使用。") : t("不同意也能正常使用。選擇同意後，才會載入 Google／Meta，記錄公開頁面及導覽按鈕；不傳送會員、學員或訂單資料。平台仍會接收 IP、瀏覽器等技術資訊。")}</p>
        {(siteTracking.isLocal() || preferenceConfig.gtmPreview && !preferenceConfig.live) && <p className="rounded-lg bg-blue-50 p-2 text-blue-900">{t("本機僅測試偏好，不載入外部追蹤。")}</p>}
        {siteTracking.privacySignal() && <p className="rounded-lg bg-amber-50 p-2 text-amber-900">{t("已依瀏覽器的隱私訊號關閉追蹤。")}</p>}
        {(preferenceConfig.ga4 || preferenceConfig.gtmPreview) && <label className="flex min-h-11 items-center gap-3"><input className="h-5 w-5" type="checkbox" checked={choice.analytics} disabled={siteTracking.privacySignal() || Boolean(preferenceConfig.gtmPreview && pendingPreview && !choice.analytics)} onChange={event => setChoice({...choice, analytics: event.target.checked})}/>{t("Google 網站分析（選用）")}</label>}
        {preferenceConfig.meta && <label className="flex min-h-11 items-center gap-3"><input className="h-5 w-5" type="checkbox" checked={choice.marketing} disabled={siteTracking.privacySignal() || Boolean(preferenceConfig.live && pendingPreview && !choice.marketing)} onChange={event => setChoice({...choice, marketing: event.target.checked})}/>{t("Meta 行銷分析（選用）")}</label>}
        <p className="text-xs leading-5">{preferenceConfig.live ? t("偏好保留 90 天，可隨時在首頁從「隱私設定」撤回。變更偏好後會重新開啟首頁以套用選擇。平台已收到的資料仍會保留。") : preferenceConfig.gtmPreview ? t("偏好保留 90 天，可隨時從「隱私設定」撤回；撤回後立即移除模擬容器。") : t("偏好保留 90 天，可隨時從「隱私設定」撤回；撤回後立即停止追蹤，按「重新整理」可完全移除已載入的追蹤程式，不會刪除平台已收到的資料。")}<SiteLink className="underline" to="/privacy-policy">{t("查看隱私權政策")}</SiteLink></p>
        <div className="grid grid-cols-2 gap-3"><button type="button" onClick={() => save({analytics: false, marketing: false})} className="min-h-11 rounded-xl border border-slate-400 bg-white px-3 font-semibold">{t("全部拒絕")}</button><button type="button" onClick={() => save(choice)} className="min-h-11 rounded-xl border border-[#2b5f8f] bg-[#2b5f8f] px-3 font-semibold text-white">{t("儲存選擇")}</button></div>
      </section>}
    {refreshNeeded && <div role="status" className="mt-2 flex items-center justify-between gap-3 rounded-xl border border-slate-300 bg-white p-3 shadow-lg"><p>{siteTracking.containerStopped?.() ? t("已要求追蹤程式停止，但已載入的程式無法卸載；請按「重新整理」完全移除。") : t("追蹤設定已變更並已停止追蹤，請按「重新整理」完成套用。")}</p><button type="button" onClick={() => window.location.reload()} className="min-h-11 shrink-0 rounded-xl border border-[#2b5f8f] px-4 font-semibold text-[#2b5f8f]">{t("重新整理")}</button></div>}
    {notice && <p role="alert" className="mt-2 rounded-xl border border-amber-300 bg-amber-50 p-3 text-amber-900">{t(notice)}</p>}
  </aside>;
}
