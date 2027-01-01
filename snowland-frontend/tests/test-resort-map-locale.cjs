const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),Module=require('node:module'),vm=require('node:vm')
const root=path.resolve(__dirname,'..'),req=Module.createRequire(path.join(root,'package.json')),React=req('react'),ts=req('typescript'),render=req('react-dom/server').renderToStaticMarkup
function all(node,p,out=[]){if(!node||typeof node!=='object')return out;if(p(node))out.push(node);for(const child of React.Children.toArray(node.props?.children))all(child,p,out);return out}
function load(file,language){const states=[],refs=[];let cursor=0,refCursor=0;const ctx={exports:{},require:name=>{
 if(name==='react')return{...React,useMemo:fn=>fn(),useEffect:()=>{},useId:()=>':map-test:',useRef:value=>{const index=refCursor++;return refs[index]??(refs[index]={current:value});},useState:initial=>{const index=cursor++;if(!(index in states))states[index]=typeof initial==='function'?initial():initial;return[states[index],value=>states[index]=typeof value==='function'?value(states[index]):value]}}
 if(name.includes('contexts/SiteLocale'))return require('./helpers/site-locale-harness.cjs')(React,language)
 if(name==='./SiteLink')return props=>React.createElement('a',{href:'/snowland'+props.to},props.children)
 throw Error(name)
 }};vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.join(root,'src/components/site',file),'utf8'),{compilerOptions:{target:ts.ScriptTarget.ES2020,jsx:ts.JsxEmit.React,module:ts.ModuleKind.CommonJS,esModuleInterop:true}}).outputText,ctx);return{states,render:props=>{cursor=0;refCursor=0;return ctx.exports.default(props)}}}
const knownTags=new Set()
for(const file of ['resortLegacyData.js','skiResorts.ts','resortNavigation.js']){const ast=ts.createSourceFile(file,fs.readFileSync(path.join(root,'src/data/site',file),'utf8'),99,true);function walk(n){if(ts.isPropertyAssignment(n)&&n.name.text==='tags'&&ts.isArrayLiteralExpression(n.initializer))for(const value of n.initializer.elements)if(ts.isStringLiteral(value)&&/[\u3400-\u9fff]/.test(value.text))knownTags.add(value.text);ts.forEachChild(n,walk)}walk(ast)}
const resort={slug:'tomamu',nameChinese:'QA自訂雪場',nameEnglish:'QA Resort',region:'道北',tags:['QA自訂標籤',...knownTags],heroImage:'/vite.svg',route:'/course/tomamu'}
for(const language of ['en','ja']){
 const map=load('HokkaidoMap.jsx',language),props={resorts:[resort]},tree=map.render(props),html=render(tree)
 assert.ok(html.includes(language==='en'?'Zoom in on map':'地図を拡大'))
 assert.ok(html.includes(language==='en'?'Northern Hokkaido':'道北'))
 assert.ok(html.includes('QA自訂雪場')&&html.includes('QA自訂標籤'))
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
    viewportClick(map.render(props))(pointerEvent(target.x, target.y));
    const chooser = chooserIn(map.render(props));
    if (expected.length > 1) {
      assert.ok(chooser);
      assert.equal(chooser.props['aria-label'], 'Choose a resort marker');
      const options = all(chooser, (node) => node.type === 'li').map((node) => node.props.children);
      assert.deepEqual(options.map(({props}) => props.children[0]), expected.map(({slug}) => slug));
      assert.ok(options.length < 14, 'Distant pins stay out of the chooser');
      options.find(({props}) => props.children[0] === target.slug).props.onClick();
      assert.equal(focusedMarker, expected[0].slug, 'Closing the chooser restores a marker focus');
    } else {
      assert.ok(!chooser, 'An isolated marker is picked directly');
    }
    assert.equal(map.states[0], target.slug);
    assert.ok(!chooserIn(map.render(props)));
  }

  const teine = locations.find(({slug}) => slug === 'teine');
  viewportClick(map.render(props))(pointerEvent(teine.x, teine.y, {dataset: {resortMarker: 'teine'}}));
  const chooser = chooserIn(map.render(props));
  assert.ok(chooser, 'Teine overlaps another marker at the default zoom');
  let prevented = false;
  chooser.props.onKeyDown({key: 'Escape', preventDefault: () => { prevented = true; }});
  assert.equal(focusedMarker, 'teine');
  assert.ok(prevented && !chooserIn(map.render(props)), 'Escape closes the chooser');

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
