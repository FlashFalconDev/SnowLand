const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),React=req('react'),ts=req('typescript'),render=req('react-dom/server').renderToStaticMarkup
function all(node,p,out=[]){if(!node||typeof node!=='object')return out;if(p(node))out.push(node);for(const child of React.Children.toArray(node.props?.children))all(child,p,out);return out}
function load(file,language){const states=[],refs=[];let cursor=0,refCursor=0;const ctx={exports:{},require:name=>{
 if(name==='react')return{...React,useCallback:fn=>fn,useMemo:fn=>fn(),useEffect:()=>{},useId:()=>':map-test:',useRef:value=>{const index=refCursor++;return refs[index]??(refs[index]={current:value});},useState:initial=>{const index=cursor++;if(!(index in states))states[index]=typeof initial==='function'?initial():initial;return[states[index],value=>states[index]=typeof value==='function'?value(states[index]):value]}}
 if(name.includes('contexts/SiteLocale'))return require('./helpers/site-locale-harness.cjs')(React,language)
 if(name==='./SiteLink')return props=>React.createElement('a',{href:'/snowland'+props.to},props.children)
 throw Error(name)
 }};vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(root,'src/components/site',file),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2020,jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,esModuleInterop:true}}).outputText,ctx);return{states,render:props=>{cursor=0;refCursor=0;return ctx.exports.default(props)}}}
const knownTags=new Set()
for(const file of ['resortLegacyData.js','skiResorts.ts','resortNavigation.js']){const ast=ts.createSourceFile(file,fs.readFileSync(path.join(root,'src/data/site',file),'utf8'),99,true);function walk(n){if(ts.isPropertyAssignment(n)&&n.name.text==='tags'&&ts.isArrayLiteralExpression(n.initializer))for(const value of n.initializer.elements)if(ts.isStringLiteral(value)&&/[\u3400-\u9fff]/.test(value.text))knownTags.add(value.text);ts.forEachChild(n,walk)}walk(ast)}
const resort={slug:'tomamu',nameChinese:'QA自訂雪場',nameEnglish:'QA Resort',region:'道北',tags:['QA自訂標籤',...knownTags],heroImage:'/vite.svg',route:'/course/tomamu',detailRoute:'/course/tomamu'}
for(const language of ['en','ja']){
 const map=load('HokkaidoMap.jsx',language),props={resorts:[resort]},tree=map.render(props),html=render(tree)
 assert.ok(html.includes(language==='en'?'Zoom in on map':'地図を拡大'))
 assert.ok(html.includes(language==='en'?'Northern Hokkaido':'道北'))
 assert.ok(html.includes('QA自訂雪場')&&html.includes('QA自訂標籤'))
 const doc=new (req('jsdom').JSDOM)(html).window.document;
 const viewport=doc.querySelector('[class*="aspect-[16/9]"]');
 assert.ok(viewport?.classList.contains('overflow-hidden'),'The zoom viewport clips the map');
 assert.ok(viewport.classList.contains('rounded-sm'),'The zoom viewport clips its rounded corners');
 const cards=[...doc.querySelectorAll('div')].filter(node=>node.classList.contains('shadow-[0_16px_30px_rgba(15,23,42,0.18)]'));
 assert.equal(cards.length,2,'Both responsive cards have the same shadow');
 for(const card of cards){
  assert.equal(card.parentElement,viewport.parentElement,'Both responsive cards sit alongside the zoom viewport');
  assert.ok(!card.closest('.overflow-hidden'),'Card shadow must be outside the clipped zoom viewport');
 }
 const locale=require('./helpers/site-locale-harness.cjs')(React,language)
 for(const tag of knownTags){const translated=locale.translateSiteText(language,tag);assert.notEqual(translated,tag,language+' catalog tag '+tag);assert.ok(html.includes(translated))}
 const zoom=all(tree,n=>n.type==='button'&&n.props['aria-label']===(language==='en'?'Zoom in on map':'地図を拡大'))[0]
 zoom.props.onClick();assert.ok(map.states[3]>1,'Translated zoom button must change scale')
 const marker=all(map.render(props),n=>n.type==='button'&&String(n.props['aria-label']).includes('QA自訂雪場'))[0]
 marker.props.onClick({detail:0});assert.equal(map.states[0],null);marker.props.onClick({detail:0});assert.equal(map.states[0],'tomamu')
 const card=load('ResortCard.jsx',language),markup=render(card.render({resort}))
 assert.ok(markup.includes(language==='en'?'View resort information':'スキー場の詳細を見る'))
 assert.ok(markup.includes('href="/snowland/course/tomamu"'));assert.ok(markup.includes('QA自訂雪場')&&markup.includes('QA自訂標籤'))
 const {region, ...resortWithoutRegion}=resort
 assert.ok(render(card.render({resort:resortWithoutRegion})).includes('href="/snowland/course/tomamu"'))
 assert.ok(render(map.render({resorts:[resortWithoutRegion]})).includes('QA自訂雪場'))
 console.log('PASS resort map/card locale',language,'zoom, marker toggle, canonical target and original custom name/tag')
}

// Exercise the real navigation gate with the same first-record semantics as the page.
const hooks = {exports:{},require(name){
 if (name==='react') return React;
 if (name==='../api/booking' || name==='../contexts/SiteLocale') return {};
 throw Error(name);
}};
vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(root,'src/hooks/useSiteContent.js'),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2020,module:ts.ModuleKind.CommonJS}}).outputText,hooks);
const {siteContentToResort}=hooks.exports;
const cardItem={external_id:'rusutsu',status:'active',title:'留壽都',subtitle:'Rusutsu',tags:[],link_url:'/course/incorrect-target'};
const published={external_id:'rusutsu',status:'active',metadata:{resort:{description:'可見的雪場介紹'}}};
const cases=[
 ['published',{items:[published]},'/course/rusutsu'],
 ['missing',{items:[]},null],
 ['loading',{items:[published],isLoading:true},null],
 ['failed',{items:[published],error:new Error('test')},null],
 ['not active',{items:[{...published,status:'draft'}]},null],
 ['invalid metadata',{items:[{...published,metadata:{resort:[]}}]},null],
 ['blank details',{items:[{...published,metadata:{resort:{description:'  '}}}]},null],
 ['first match unavailable',{items:[{...published,metadata:{}},published]},null],
];
for(const [label,details,expected] of cases){
 const entry=siteContentToResort(cardItem,details);
 assert.equal(entry.detailRoute,expected,label);
 const cardMarkup=render(load('ResortCard.jsx','en').render({resort:entry}));
 const mapMarkup=render(load('HokkaidoMap.jsx','en').render({resorts:[entry]}));
 const href='/snowland/course/rusutsu';
 assert.ok(cardMarkup.includes(cardItem.title),label+' keeps the card');
 assert.ok(mapMarkup.includes(cardItem.title),label+' keeps the marker and information');
 assert.equal(cardMarkup.includes('href="'+href+'"'),Boolean(expected),label+' card navigation');
 assert.equal(mapMarkup.split('href="'+href+'"').length-1,expected?2:0,label+' desktop and mobile navigation');
 assert.ok(!cardMarkup.includes('/course/incorrect-target')&&!mapMarkup.includes('/course/incorrect-target'));
 for(const [language,notice] of [['zh-Hant','雪場介紹準備中。'],['en','Resort introduction coming soon.'],['ja','スキー場紹介は準備中です。']]){
  const card=render(load('ResortCard.jsx',language).render({resort:entry}));
  const map=render(load('HokkaidoMap.jsx',language).render({resorts:[entry]}));
  const showsNotice=!expected&&!details.isLoading&&!details.error;
  assert.equal(card.split(notice).length-1,showsNotice?1:0,label+' card notice '+language);
  assert.equal(map.split(notice).length-1,showsNotice?2:0,label+' map notices '+language);
 }
}
for(const error of [new Error('503'),new Error('Network Error'),new Error('timeout')]){
 for(const slug of ['kamui','mt-racey','sapporo-kokusai','sahoro']){
  const catalog={...cardItem,external_id:slug,link_url:'/course/'+slug};
  const entry=siteContentToResort(catalog,{items:[],error});
  assert.equal(entry.detailRoute,'/course/'+slug);
  assert.equal(entry.detailPendingPublication,false);
  assert.equal(siteContentToResort(catalog,{items:[]}).detailRoute,null,'Successful empty never opens the detail route');
 }
}
assert.equal(siteContentToResort({...cardItem,external_id:'tomamu'},{items:[],isLoading:true}).detailRoute,'/course/tomamu');
console.log('PASS public resort details, shared desktop/mobile link eligibility and standalone Tomamu');

const slugs = ['tomamu', 'kamui', 'asahikawasantapresentpark', 'pippu', 'canmore', 'mt-racey',
  'sapporo-kokusai', 'sahoro', 'rusutsu', 'furano', 'teine', 'onze', 'asari', 'kiroro'];
const resorts = slugs.map((slug) => ({...resort, slug, nameChinese: slug, nameEnglish: ''}));

const pointerEvent = (x, y, control = null) => ({
  clientX: x, clientY: y, detail: 1, target: { closest: () => control },
});
const markersIn = (tree) => all(tree, (node) => node.type === 'button' && node.props['data-resort-marker']);
const chooserIn = (tree) => all(tree, (node) => node.type === 'section')[0];
const viewportClick = (tree) => all(tree, (node) => node.type === 'div' && node.props.onTouchStart)[0].props.onClick;

for (const {width, height} of [{width: 342, height: 192}, {width: 1200, height: 675}]) {
  const map = load('HokkaidoMap.jsx', 'en');
  const props = {resorts};
  const pins = markersIn(map.render(props));
  assert.equal(pins.length, 14, 'Every marker is rendered at the default zoom');
  let displayScale = 1;
  let focusedMarker;
  const locations = pins.map(({props: pin, ref}) => {
    const slug = pin['data-resort-marker'];
    const x = parseFloat(pin.style.left) * width / 100;
    const y = parseFloat(pin.style.top) * height / 100;
    assert.match(pin.className, /h-4 w-4 md:h-5 md:w-5/);
    assert.ok(React.Children.toArray(pin.children).some((node) => node.type === 'svg'), 'The original pin icon is rendered');
    ref({
      getBoundingClientRect: () => ({left: x * displayScale - 8, top: y * displayScale - 8, width: 16, height: 16}),
      focus: () => { focusedMarker = slug; },
    });
    return {slug, x, y};
  });
  assert.deepEqual(pins.map(({props}) => props['data-resort-marker']), slugs);
  assert.ok(!chooserIn(map.render(props)), 'The list only appears after a click');

  for (const target of locations) {
    const expected = locations.filter(({x, y}) => Math.hypot(x - target.x, y - target.y) <= 22);
    if (expected.length === 1 && map.states[0] === target.slug) {
      viewportClick(map.render(props))(pointerEvent(target.x, target.y));
      assert.equal(map.states[0], null, 'A second click hides the selected card');
    }
    viewportClick(map.render(props))(pointerEvent(target.x, target.y));
    const chooser = chooserIn(map.render(props));
    if (expected.length > 1) {
      assert.ok(chooser);
      assert.equal(chooser.props['aria-label'], 'Choose a resort marker');
      const options = all(chooser, (node) => node.type === 'li').map((node) => node.props.children);
      assert.deepEqual(options.map(({props}) => props.children[0]), expected.map(({slug}) => slug));
      assert.ok(options.length < 14, 'Distant pins stay out of the chooser');
      options.find(({props}) => props.children[0] === target.slug).props.onClick();
      assert.equal(focusedMarker, target.slug, 'Selection focuses the chosen marker');
    } else {
      assert.ok(!chooser, 'An isolated marker is picked directly');
    }
    assert.equal(map.states[0], target.slug);
    assert.ok(!chooserIn(map.render(props)));
  }

  const teine = locations.find(({slug}) => slug === 'teine');
  displayScale = 12;
  viewportClick(map.render(props))(pointerEvent(teine.x * 12, teine.y * 12));
  assert.equal(map.states[0], 'teine');
  assert.ok(!chooserIn(map.render(props)), 'Teine is picked directly once its hit area separates');
  viewportClick(map.render(props))(pointerEvent(0, 0));
  assert.equal(map.states[0], 'teine', 'Clicking outside hit areas leaves the selected marker unchanged');
}

for (const [language, heading, close] of [
  ['zh-Hant', '選擇雪場標記', '關閉'],
  ['en', 'Choose a resort marker', 'Close'],
  ['ja', 'スキー場マーカーを選択', '閉じる'],
]) {
  const map = load('HokkaidoMap.jsx', language);
  const props = {resorts: resorts.slice(0, 3)};
  const pins = markersIn(map.render(props));
  // The third pin overlaps the second pin's area but is out of range at the click.
  pins.forEach(({ref}, index) => ref({
    getBoundingClientRect: () => ({left: 100 + 19 * index - 8, top: 100 - 8, width: 16, height: 16}),
    focus: () => {},
  }));
  const viewport = all(map.render(props), (node) => node.type === 'div' && node.props.onTouchStart)[0];
  viewport.props.onPointerUp({isPrimary:true, pointerType:'touch', clientX:100, clientY:100});
  // The touch-generated click was adjusted to the second pin's center.
  viewport.props.onClick(pointerEvent(119, 100));
  const chooser = chooserIn(map.render(props));
  assert.equal(chooser.props['aria-label'], heading);
  const hitNames = all(chooser, (node) => node.type === 'li').map((node) => node.props.children.props.children[0]);
  assert.deepEqual(hitNames, slugs.slice(0, 2), 'Selection uses the actual touch location');
  const closeButton = all(chooser, (node) => node.type === 'button' && node.props.children === close)[0];
  assert.ok(closeButton);
  closeButton.props.onClick();
  assert.ok(!chooserIn(map.render(props)));
}
console.log('PASS all 14 default map pins, local hit testing, direct zoom selection and keyboard-accessible chooser in all three languages');

// Exercise the component with real React effects and DOM focus across the map and its controls.
const dom = new (req('jsdom').JSDOM)('<button id="outside">Outside</button><div id="map"></div>', {pretendToBeVisual: true});
const {window} = dom;
const {document} = window;
const previousGlobals = {window: global.window, document: global.document, IS_REACT_ACT_ENVIRONMENT: global.IS_REACT_ACT_ENVIRONMENT};
Object.assign(global, {window, document, IS_REACT_ACT_ENVIRONMENT: true});
window.HTMLElement.prototype.scrollIntoView = () => {};
const {act} = React;
const app = req('react-dom/client').createRoot(document.querySelector('#map'));
const translations = require('./helpers/site-locale-harness.cjs')(React);
let locale = 'zh-Hant';
const scope = {
  exports: {}, window, document, setTimeout, clearTimeout,
  require(name) {
    if (name === 'react') return React;
    if (name === '../../contexts/SiteLocale') {
      return {useSiteLocale: () => ({
        locale,
        t: (text, values) => translations.translateSiteText(locale, text, values),
      })};
    }
    if (name === './SiteLink') return props => React.createElement('a', {href:props.to}, props.children);
    throw Error(name);
  },
};
const mapSource = fs.readFileSync(path.join(root,'src/components/site/HokkaidoMap.jsx'),'utf8');
vm.runInNewContext(ts.transpileModule(mapSource, {
  compilerOptions: {jsx:ts.JsxEmit.React, module:ts.ModuleKind.CommonJS, esModuleInterop:true},
}).outputText, scope);
const MapView = scope.exports.default;

try {
  const names = ['tomamu', 'kamui', 'teine'];
  const mapResorts = names.map(slug => ({...resort, slug, nameChinese:slug, tags:[]}));
  const renderMap = () => act(() => app.render(React.createElement(MapView, {resorts:mapResorts, initialActiveSlug:'teine'})));
  renderMap();
  const findPin = (slug) => document.querySelector('[data-resort-marker="' + slug + '"]');
  const zoom = (label) => document.querySelector('button[aria-label="' + label + '"]');
  const viewport = zoom('放大地圖').parentElement.parentElement;
  const chooser = () => document.querySelector('#map section');
  const selected = () => names.find(slug => findPin(slug).getAttribute('aria-pressed') === 'true');
  [100,119,230].forEach((x,index) => {
    findPin(names[index]).getBoundingClientRect = () => ({left:x-8,top:92,width:16,height:16});
  });

  const mouse = (type, node, x) => {
    const event = new window.MouseEvent(type, {bubbles:true, cancelable:true, clientX:x, clientY:100, detail:1});
    Object.defineProperties(event, {pointerType:{value:'mouse'}, isPrimary:{value:true}});
    node.dispatchEvent(event);
  };
  const click = (x, node = viewport, fromX = x, fromNode = node, toNode = node) => act(() => {
    mouse('pointerdown',fromNode,fromX);
    mouse('pointerup',toNode,x);
    mouse('click',node,x);
  });

  click(100,viewport,20,viewport,findPin('tomamu'));
  assert.ok(!chooser(), 'Dragging from empty map to an overlap must not open the list');
  assert.equal(selected(),'teine');
  click(100,viewport,230,findPin('teine'),findPin('tomamu'));
  assert.ok(!chooser(), 'Dragging between markers must not open the list');
  assert.equal(selected(),'teine');
  click(220,viewport,100,findPin('tomamu'));
  assert.ok(!chooser(), 'Dragging beside a marker must not open the list');
  assert.equal(selected(),'teine','Dragging beside the active marker must not toggle it');
  click(224,viewport,230,findPin('teine'));
  assert.equal(selected(),undefined,'A six-pixel movement still counts as a click');
  click(230,findPin('teine'));
  assert.equal(selected(),'teine');
  click(230,findPin('teine'));
  assert.equal(selected(),undefined,'A repeated pointer click hides the card');
  click(230,findPin('teine'));

  const openChooser = () => {
    click(100,findPin('tomamu'));
    assert.ok(chooser(),'The overlapping markers open a chooser');
  };
  openChooser();
  assert.ok(document.activeElement === chooser().querySelector('li button'),'Opening the chooser focuses its first option');
  act(() => chooser().querySelectorAll('li button')[1].click());
  assert.equal(selected(),'kamui');
  assert.ok(document.activeElement === findPin('kamui'),'Choosing an option returns focus to its marker');
  openChooser();
  const outside = document.querySelector('#outside');
  outside.focus();
  act(() => outside.dispatchEvent(new window.KeyboardEvent('keydown', {key:'Escape',bubbles:true,cancelable:true})));
  assert.ok(!chooser(),'Escape closes the chooser even after focus leaves it');
  assert.ok(document.activeElement === findPin('tomamu'),'Escape restores focus to the initiating marker');

  openChooser();
  locale = 'ja';
  renderMap();
  assert.ok(!chooser(),'Changing the language closes the chooser on the same mounted map');
  locale = 'zh-Hant';
  renderMap();

  for (const label of ['放大地圖','縮小地圖']) {
    openChooser();
    act(() => zoom(label).click());
    assert.ok(!chooser(),label+' closes the chooser');
  }
  openChooser();
  const pinch = (type,touches) => {
    const event = new window.Event(type,{bubbles:true,cancelable:true});
    Object.defineProperty(event,'touches',{value:touches});
    viewport.dispatchEvent(event);
  };
  act(() => pinch('touchstart',[{clientX:80,clientY:100},{clientX:120,clientY:100}]));
  assert.ok(!chooser(),'Starting a two-finger pinch closes the chooser');
  act(() => pinch('touchmove',[{clientX:60,clientY:100},{clientX:140,clientY:100}]));
  assert.match(viewport.querySelector('img').parentElement.style.transform,/scale\(2\)/);
  act(() => pinch('touchend',[]));

  // The bot layout places this card inside the click-listening viewport.
  const cardText = document.querySelector('#map .hidden[aria-live="polite"] .font-display');
  assert.ok(cardText);
  click(100,cardText);
  assert.ok(!chooser(),'Clicking text on the card does not reach overlapping markers behind it');
  assert.equal(selected(),'kamui');

  const returnResorts = ['teine','asari','furano'].map(slug => ({...resort, slug, nameChinese:slug, tags:[]}));
  act(() => app.render(React.createElement(MapView, {resorts:returnResorts, initialActiveSlug:'asari'})));
  [100,119,230].forEach((x,index) => {
    findPin(returnResorts[index].slug).getBoundingClientRect = () => ({left:x-8,top:92,width:16,height:16});
  });
  click(230,findPin('furano'));
  assert.equal(findPin('furano').getAttribute('aria-pressed'),'true');
  click(100,findPin('teine'));
  assert.ok(chooser(),'Clicking the overlapping Teine marker opens the chooser');
  click(230,findPin('furano'));
  assert.ok(!chooser(),'Picking Furano again closes the chooser');
  assert.equal(document.querySelector('#map .hidden[aria-live="polite"] .font-display')?.textContent,
    'furano','Picking the selected Furano marker while the Teine chooser is open shows its card');
} finally {
  act(() => app.unmount());
  dom.window.close();
  Object.assign(global, previousGlobals);
}
console.log('PASS pointer drag threshold, chooser focus and Escape, language change, zoom controls, pinch, and card click isolation');
