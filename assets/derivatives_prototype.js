(function () {
    var c = window.dashAgGridComponentFunctions = window.dashAgGridComponentFunctions || {};
    var h = React.createElement;
    var grid = window.dashAgGridFunctions = window.dashAgGridFunctions || {};
    grid.derivativeRfqPriorityOrder = (left, right) => ["Urgent", "High", "Normal"].indexOf(left) -
        ["Urgent", "High", "Normal"].indexOf(right);
    c.DerivativeRfqPriority = function(p) {
        const name = ["Normal", "High", "Urgent"].includes(p.value) ? p.value : "Normal";
        return h("span", {className:"dp-priority-dot dp-priority-" + name.toLowerCase(), title:name, "aria-label":name});
    };

    function timerState(deadline, now) {
        const end = Date.parse(deadline);
        if (!Number.isFinite(end)) return {label:"—", state:""};
        let seconds = Math.ceil((end - now) / 1000);
        if (seconds <= 0) return {label:"Expired", state:"expired"};
        const state = seconds <= 300 ? "near" : "";
        const hours = Math.floor(seconds / 3600);
        seconds %= 3600;
        const label = [Math.floor(seconds / 60), seconds % 60].map(n => String(n).padStart(2, "0")).join(":");
        return {label:hours ? String(hours).padStart(2, "0") + ":" + label : label, state};
    }

    c.DerivativeRfqTimer = function(p) {
        const closed = !p.data || p.data.closed;
        const deadline = closed ? null : p.value;
        const [now, setNow] = React.useState(Date.now);
        React.useEffect(() => {
            setNow(Date.now());
            if (!deadline || Date.parse(deadline) <= Date.now()) return;
            const tick = window.setInterval(() => {
                const stamp = Date.now();
                setNow(stamp);
                if (stamp >= Date.parse(deadline)) window.clearInterval(tick);
            }, 1000);
            return () => window.clearInterval(tick);
        }, [deadline]);
        const timer = timerState(deadline, now);
        const title = p.value ? "Quote deadline " + p.value.slice(11, 16) + " São Paulo" : "Set quote deadline";
        const props = {className:"dp-timer", "data-state":timer.state, title};
        if (!closed) Object.assign(props, {type:"button", "aria-label":title + " · Edit", onClick:event => {
            event.stopPropagation();
            p.setData({action:"deadline", id:p.data.id});
        }});
        return h(closed ? "span" : "button", props,
            deadline ? h("svg",{viewBox:"0 0 24 24",width:13,height:13,fill:"none",stroke:"currentColor",
                strokeWidth:1.7,strokeLinecap:"round","aria-hidden":true},h("circle",{cx:12,cy:12,r:9}),
                h("path",{d:"M12 7v5l3 2"})) : null, timer.label);
    };
    function format(value, unit) {
        return value == null || value === "" ? "—" : Number(value).toLocaleString("en-US", {minimumFractionDigits:2, maximumFractionDigits:4}) + (unit === "Percentage" ? "%" : "");
    }
    function formatDelta(value, unit) {
        const label = ['Quantity', 'Shares', 'Contracts'].includes(unit) ? 'shs / cts' : unit;
        return format(value, unit) + (label && unit !== 'Percentage' ? ' ' + label : '');
    }
    function barrierDirection(unit,reference,level) {
        var base=unit==='Percentage'?100:unit==='Nominal'?reference:null;
        if(typeof level!=='number'||!Number.isFinite(level)||level<=0||typeof base!=='number'||!Number.isFinite(base)||base<=0||level===base)return '';
        return level>base?'Up':'Down';
    }
    function canEditBorrow(data) {
        return data.underlying_enabled !== false && ['BUY', 'OWN'].includes(data.underlying_position);
    }
    c.DerivativeRfqView = function (p) {
        return h("button", {type:"button",className:"dp-view", title:p.data.persisted?"View RFQ summary":"View structure", "aria-label":"View " + p.data.underlying,
            onClick:function(e){e.stopPropagation();p.setData({id:p.data.id});}},
            h("svg",{viewBox:"0 0 24 24",width:17,height:17,fill:"none",stroke:"currentColor",strokeWidth:1.6,"aria-hidden":true},
                h("path",{d:"M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z"}),h("circle",{cx:12,cy:12,r:3})));
    };
    c.DerivativeRowActions = function (p) {
        if (!p.data) return null;
        const rfqText = p.data.rfq_text;
        return h("div", {className:"dp-row-actions"},
            h(c.DerivativeRfqView, p),
            h("button", {type:"button", className:"dp-copy-rfq", disabled:!rfqText,
                title:rfqText ? "Share RFQ" : "No saved RFQ text", "aria-label":"Share RFQ",
                "aria-haspopup":"dialog",
                onClick:event => {
                    event.stopPropagation();
                    if(rfqText) p.setData({action:"share",id:p.data.id});
                }},
                h("svg", {viewBox:"0 0 24 24", width:16, height:16, fill:"none", stroke:"currentColor",
                    strokeWidth:1.6, strokeLinecap:"round", strokeLinejoin:"round", "aria-hidden":true},
                    h("path", {d:"M12 15V3m-4 4 4-4 4 4M7 10H5v11h14V10h-2"}))),
            p.value && p.data.persisted ? h(c.DerivativeExecutionButton, p) : null,
            p.data.closed && p.data.can_renew ? h("button", {
                type:"button", className:"dp-renew-rfq", title:"Refresh RFQ", "aria-label":"Refresh RFQ",
                onClick:event => {
                    event.stopPropagation();
                    p.setData({action:"renew",id:p.data.id});
                }},
                h("svg",{viewBox:"0 0 24 24",width:16,height:16,fill:"none",stroke:"currentColor",
                    strokeWidth:1.6,strokeLinecap:"round",strokeLinejoin:"round","aria-hidden":true},
                    h("path",{d:"M20 7v5h-5M4 17v-5h5M5 8a8 8 0 0 1 13.2-2L20 8M4 16l1.8 2A8 8 0 0 0 19 16"}))) : null,
            p.canArchive && !p.data.closed ? h("button", {
                type:"button", className:"dp-archive-rfq", title:"Archive RFQ", "aria-label":"Archive RFQ",
                onClick:event => {
                    event.stopPropagation();
                    p.setData({action:"archive",rfq_id:p.data.id});
                }},
                h("svg",{viewBox:"0 0 24 24",width:16,height:16,fill:"none",stroke:"currentColor",
                    strokeWidth:1.6,strokeLinecap:"round",strokeLinejoin:"round","aria-hidden":true},
                    h("path",{d:"M3 5h18v4H3zM5 9v11h14V9M10 13h4"}))) : null);
    };
    function smallNumber(value) {
        return value == null ? '—' : Number(value).toLocaleString('en-US',{maximumFractionDigits:4});
    }
    function legText(l) {
        var prefix=(l.direction==='Buy'?'+':'−')+(l.ratio===100?'':smallNumber(l.ratio/100));
        return prefix+l.option.charAt(0)+(l.solve==='Strike'?'?':smallNumber(l.strike));
    }
    c.DerivativeRfqUnderlying=function(p){
        return h('div',{className:'dp-underlying-card'},h('strong',{},p.value),h('small',{},'Ref. '+format(p.data.reference,'Nominal')));
    };
    c.DerivativeRfqTwoLine=function(p){
        var primary=p.colDef.field==='size_value'?p.data.size_text:p.value;
        return h('div',{className:'dp-two-line'},h('strong',{},primary),h('small',{},p.data[p.secondary]));
    };
    c.DerivativeRfqStrategy=function(p){
        var legs=p.data.legs||[],limit=legs.length>3||legs.some(l=>l.barrier!=='None')?2:3;
        var chips=legs.slice(0,limit).map(function(l){
            var result=[h('span',{key:l.id,className:'dp-leg-chip dp-chip-'+(l.solve==='Strike'?'solve':l.direction.toLowerCase()),title:legText(l)+' · '+p.data.unit},legText(l))];
            if(l.barrier!=='None')result.push(h('span',{key:l.id+'barrier',className:'dp-leg-chip dp-chip-barrier'},l.barrier+(l.solve==='Barrier Level'?'?':smallNumber(l.level))));
            if(l.solve==='Rebate')result.push(h('span',{key:l.id+'rebate',className:'dp-leg-chip dp-chip-solve'},'R?'));
            else if(l.barrier!=='None' && l.rebate!=null)result.push(h('span',{key:l.id+'rebate',className:'dp-leg-chip dp-chip-barrier'},'R'+smallNumber(l.rebate)));
            return result;
        });
        return h('div',{className:'dp-strategy-card',title:p.data.structure_text},h('strong',{},p.value),
            h('div',{className:'dp-leg-chips'},h('div',{className:'dp-chip-track'},...chips),
                legs.length>limit?h('span',{className:'dp-more-legs'},'+'+(legs.length-limit)+' legs'):null));
    };
    c.DerivativeRfqCategory=function(p){
        return h('div',{className:'dp-category-cell',title:p.data.quote_kind||p.value},
            h('span',{className:'dp-category dp-category-'+String(p.value).toLowerCase()},String(p.value).toUpperCase()),
            h('small',{},p.data.target_label));
    };
    c.DerivativeRfqQuote = function(p){
        const q = p.value;
        const passed = q?.status === 'PASS';
        const missing = !passed && q?.value == null && !q?.legacy_text;
        const best = !missing && !passed && q.best === true;
        const maker = p.maker || p.colDef?.headerName || 'Market maker';
        const editable = p.data && !p.data.closed && (p.data.quote_makers || []).includes(maker);
        const awaiting = missing && q?.received_rfq === true;
        const state = passed ? 'Pass' : awaiting ? 'Awaiting response' : missing ? 'No quote' : best ? 'Best quote' : 'Market quotation';
        const cls = 'dp-quote-card' + (missing ? ' dp-quote-missing' : best ? ' dp-quote-best' : '')
            + (passed ? ' dp-quote-pass' : '') + (awaiting ? ' dp-quote-awaiting' : '');
        const value = passed ? 'Pass' : missing ? '—' : q.legacy_text ||
            format(Number(q.value), q.unit) + (q.side ? ' ' + q.side : '');
        const delta = !passed && q?.delta != null ? 'Δ ' + formatDelta(q.delta, q.delta_unit) : null;
        const tooltip = [state, !passed && !missing ? value : null,
            q?.unit === 'Nominal' ? 'nominal' : null, delta, editable ? 'Edit response' : null].filter(Boolean).join(' · ');
        const props = {className: cls, title: tooltip};
        if(editable){
            Object.assign(props, {type:'button', 'aria-label':maker + ' · ' + tooltip,
                onClick: event => {
                    event.stopPropagation();
                    p.setData({action:'quote', id:p.data.id, maker:maker, mode:q?.status ? 'edit' : 'new'});
                }});
        }
        return h(editable ? 'button' : 'div', props,
            best ? h('span', {className:'dp-quote-check', 'aria-label':'Best quote'}, '✓') : null,
            h('strong', {}, value),
            !passed && q?.unit === 'Nominal' ? h('span', {className:'dp-quote-unit'}, 'nominal') : null,
            delta ? h('small', {}, delta) : null);
    };
    var solveFields={Strike:'strike','Barrier Level':'level',Rebate:'rebate'};
    function solveLegs(data){return data.legs.filter(l=>l.solve!=='None');}
    function solveChoices(data, leg){
        const choices = ['Strike', ...(['KI','KO'].includes(leg.barrier) ? ['Barrier Level','Rebate'] : [])];
        const other = solveLegs(data).find(l => l.id !== leg.id);
        return other ? choices.filter(choice => (choice === 'Rebate') === (other.solve === 'Rebate')) : choices;
    }
    function setLegSolve(data,leg,value){
        if(value!=='None' && !solveChoices(data,leg).includes(value))return;
        const previous = leg.solve;
        const wasActive = solveLegs(data).length > 0;
        if(value!=='None'){
            if(previous!=='None' && leg.solveOriginalValue != null)leg[solveFields[previous]]=leg.solveOriginalValue;
            leg.solveOriginalValue=leg[solveFields[value]];
            leg[solveFields[value]]=null;
        }else{
            delete leg.solveOriginalValue;
        }
        leg.solve=value;
        leg.solve_group=value==='None'?null:1;
        if(!wasActive || !solveLegs(data).length){data.premium=null;data.zero=false;data.side=value==='None'?null:'';}
    }
    var dc=window.dash_clientside=window.dash_clientside||{};
    dc.derivativeRfq={
        barrierDirection:barrierDirection,
        timerState:timerState,
        submissionFocus:function(hidden){
            const overlay=document.getElementById('dp-submission-overlay');
            const workspace=document.getElementById('dp-modal-workspace');
            if(!overlay||!workspace)return dc.no_update;
            workspace.inert=!hidden;
            if(!hidden){
                requestAnimationFrame(()=>{if(!overlay.hidden)overlay.focus();});
            }else if(document.activeElement===overlay){
                requestAnimationFrame(()=>document.getElementById('dp-create')?.focus());
            }
            return !hidden;
        },
        reduceFields:function(draft,changes,text){
            if(!draft || draft.mode==='VIEW')return null;
            var d=JSON.parse(JSON.stringify(draft.data)),before=JSON.stringify(d);
            if(text!==undefined)d.text=text||'';
            var enums={direction:['Buy','Sell'],option:['Put','Call'],barrier:['None','KI','KO'],
                solve:['None','Strike','Barrier Level','Rebate'],underlying_position:['','BUY','SELL','OWN'],
                unit:['Percentage','Nominal'],size_unit:['Shares','Financial'],borrow:['N/A','Market','Subsidized'],
                side:['','Bid','Ask'],exercise_style:['American','European'],observation:['Discrete','Continuous','European'],
                priority:['Normal','High','Urgent']};
            var numbers=['reference','size','rate','strike','level','rebate','premium','ratio'];
            (changes||[]).forEach(function(change){
                var id=change.id,name=id.field,value=change.value;
                if(name==='barrier_direction')return;
                if(Array.isArray(id.leg)||Array.isArray(name))return;
                if(numbers.includes(name) && value==='')value=null;
                if(name==='zero' && typeof value!=='boolean')return;
                var target=id.leg==='general'?d:d.legs.find(l=>l.id===id.leg);
                if(!target)return;
                if(name==='general_maturity' && target===d){
                    d.general_maturity=value||null;
                    if(d.general_maturity)d.legs.forEach(l=>{l.maturity=d.general_maturity;});
                    return;
                }
                if(name==='maturity' && target!==d && d.general_maturity)return;
                if(id.type==='dp-leg-toggle'){
                    if(typeof value!=='boolean')return;
                    if(name!=='underlying_enabled'){
                        if(value===(target[name]!=='None'))return;
                        if(value && name==='solve'){
                            const choices = solveChoices(d,target);
                            const shared = solveLegs(d)[0]?.solve;
                            value = choices.includes(shared) ? shared : choices[0];
                            if(!value)return;
                        }else{
                            value=value?'KI':'None';
                        }
                    }
                }
                if(name==='barrier' && id.type==='dp-field' && target.barrier==='None')return;
                if(enums[name] && !enums[name].includes(value))return;
                // Premium, side and zero are displayed in the selected leg but belong to the structure.
                if(['premium','side','zero'].includes(name)){
                    if(id.leg!=='general' && target.solve==='None')return;
                    target=d;
                }
                if(target[name]===value)return;
                if(target===d){
                    if (['borrow', 'rate'].includes(name) && !canEditBorrow(d)) return;
                    if(name==='unit'){
                        d.legs.forEach(l=>{
                            ['strike','level','rebate'].forEach(k=>{if(l[k]!==0)l[k]=null;});
                            if(l.solveOriginalValue!==0)delete l.solveOriginalValue;
                        });
                        if(d.premium!==0)d.premium=null;
                    }
                    if(name==='borrow')d.rate=value==='Subsidized'?0.10:d.rate;
                    if(name==='zero' && value)d.premium=0;
                }else{
                    if(name==='solve'){
                        if (target.solve==='None' && solveLegs(d).length && id.type!=='dp-leg-toggle')return;
                        setLegSolve(d,target,value);
                        return;
                    }
                    if(name==='barrier' && value==='None'){
                        target.level=null;target.rebate=null;
                        if(['Barrier Level','Rebate'].includes(target.solve))setLegSolve(d,target,'None');
                    }
                    if(name==='strike' && target.solve==='Strike' || name==='level' && target.solve==='Barrier Level' || name==='rebate' && target.solve==='Rebate')return;
                }
                target[name]=value;
            });
            d.legs.forEach(l=>{l.barrier_direction=l.barrier==='None'?'':barrierDirection(d.unit,d.reference,l.level);});
            return JSON.stringify(d)===before?null:{mode:draft.mode,data:d};
        },
        applyFields:function(values,checks,toggles,ids,zeroIds,draft,text,toggleIds){
            var events=(dc.callback_context||{}).triggered||[],changes=[];
            events.forEach(function(event){
                var split=event.prop_id.lastIndexOf('.'),id;
                try{id=JSON.parse(event.prop_id.slice(0,split));}catch(e){return;}
                if(id.type==='dp-zero'){
                    var n=(zeroIds||[]).findIndex(x=>x.leg===id.leg);
                    if(n>=0)changes.push({id:{field:'zero',leg:id.leg},value:checks[n]});
                }else if(id.type==='dp-leg-toggle'){
                    var n=(toggleIds||[]).findIndex(x=>x.leg===id.leg&&x.field===id.field);
                    if(n>=0)changes.push({id:id,value:toggles[n]});
                }else if(id.type==='dp-field'){
                    var n=(ids||[]).findIndex(x=>x.leg===id.leg&&x.field===id.field);
                    if(n>=0)changes.push({id:id,value:values[n]});
                }
            });
            return dc.derivativeRfq.reduceFields(draft,changes,text)||dc.no_update;
        },
        syncForm:function(draft,signature,ids,values,zeroIds,checks,toggleIds,toggles,previous){
            if(!draft || !(ids||[]).length || !dc.set_props)return dc.no_update;
            var d=draft.data,ro=draft.mode==='VIEW',active=solveLegs(d),selected=active[0],shared=active.length>1;
            var keyFor = id => typeof id === 'string' ? id : [id.type,id.leg,id.field].join(':');
            var layoutKey = JSON.stringify(signature);
            var sameLayout = previous && previous.layoutKey === layoutKey;
            var prior = sameLayout ? previous.props : {};
            var next = {};
            var propsChanged = !sameLayout;
            var live = new Map();
            ids.forEach((id,index)=>live.set(keyFor(id),{value:values[index]}));
            (zeroIds||[]).forEach((id,index)=>live.set(keyFor(id),{checked:checks[index]}));
            (toggleIds||[]).forEach((id,index)=>live.set(keyFor(id),{checked:toggles[index]}));
            function set(id,props) {
                var key = keyFor(id), actual = live.get(key), changes = {};
                var display = next[key] = {};
                Object.keys(props).forEach(function (name) {
                    var value = props[name];
                    if (actual && Object.hasOwn(actual,name)) {
                        if (actual[name] !== value) changes[name] = value;
                        return;
                    }
                    var encoded = display[name] = JSON.stringify(value);
                    if (prior[key]?.[name] !== encoded) {
                        propsChanged = true;
                        changes[name] = value;
                    }
                });
                if (Object.keys(changes).length) dc.set_props(id,changes);
            }
            var reveal=(id,open)=>set(id,{'data-expanded':String(open)});
            function syncValue(id,value,extra){
                var index=ids.findIndex(x=>x.leg===id.leg && x.field===id.field);
                if(index<0)return;
                var props={...(extra||{})};
                if(values[index]!==value)props.value=value;
                if(Object.keys(props).length)set(id,props);
            }
            var underlyingEnabled=d.underlying_enabled!==false;
            var position=underlyingEnabled?(d.underlying_position||''):'';
            set('dp-underlying-block',{className:'dp-underlying-leg dp-underlying-'+position.toLowerCase()});
            reveal('dp-underlying-settings',underlyingEnabled);
            set('dp-underlying-label',{children:d.underlying||'Asset'});
            set('dp-underlying-position-label',{children:underlyingEnabled?({BUY:'Buy',SELL:'Sell',OWN:'Owned'}[position]||'Position'):'Off'});
            set('dp-unit-label',{children:d.unit});
            const referenceField = {type:'dp-field',leg:'general',field:'reference'};
            if(live.has(keyFor(referenceField))){
                set(referenceField, {required: !ro && (d.unit !== 'Percentage' || d.size_unit === 'Financial')});
            }
            reveal('dp-borrow-rate',d.borrow==='Subsidized');
            var borrowLocked = ro || !canEditBorrow(d);
            syncValue({type:'dp-field',leg:'general',field:'borrow'},d.borrow,{disabled:borrowLocked});
            syncValue({type:'dp-field',leg:'general',field:'rate'},d.rate==null?'':d.rate,{disabled:borrowLocked});
            syncValue({type:'dp-field',leg:'general',field:'general_maturity'},d.general_maturity||null);
            syncValue({type:'dp-field',leg:'general',field:'priority'},d.priority||'Normal',{disabled:ro});
            syncValue({type:'dp-field',leg:'general',field:'quote_deadline'},d.quote_deadline||'',{readOnly:ro});
            d.legs.forEach(function(l){
                if(!ids.some(x=>x.leg===l.id))return;
                syncValue({type:'dp-field',leg:l.id,field:'maturity'},l.maturity||null,{disabled:ro||!!d.general_maturity});
                set({type:'dp-leg-block',leg:l.id},{className:'dp-leg dp-leg-'+l.direction.toLowerCase()+(l.solve!=='None'?' dp-leg-has-solve':'')});
                set({type:'dp-leg-side',leg:l.id},{children:l.direction,className:'dp-'+l.direction.toLowerCase()});
                set({type:'dp-leg-option',leg:l.id},{children:l.option,className:'dp-option-'+l.option.toLowerCase()});
                set({type:'dp-leg-barrier-chip',leg:l.id},{children:l.barrier==='None'?'Vanilla':l.barrier});
                set({type:'dp-barrier-direction',leg:l.id},{value:barrierDirection(d.unit,d.reference,l.level)||(l.solve==='Barrier Level'?'SOLVE':''),readOnly:true});
                reveal({type:'dp-barrier-row',leg:l.id},l.barrier!=='None');
                set({type:'dp-barrier-label',leg:l.id},{children:l.barrier==='KI'?'Knock-in configuration':'Knock-out configuration'});
                reveal({type:'dp-target-row',leg:l.id},l.solve!=='None');
                var linking=!!selected&&l.solve==='None',choices=solveChoices(d,l);
                var solveDisabled=ro||!choices.length;
                set({type:'dp-shared-solve',leg:l.id},{hidden:!shared||l.solve==='None'});
                set({type:'dp-leg-toggle',leg:l.id,field:'barrier'},{checked:l.barrier!=='None',disabled:ro});
                set({type:'dp-leg-toggle',leg:l.id,field:'solve'},{checked:l.solve!=='None',disabled:solveDisabled,label:linking?'Link to existing solve':'Solve'});
                syncValue({type:'dp-field',leg:l.id,field:'barrier'},l.barrier==='None'?'KI':l.barrier);
                syncValue({type:'dp-field',leg:l.id,field:'solve'},l.solve==='None'?null:l.solve,{data:choices,disabled:ro||choices.length<2});
                ['strike','level','rebate'].forEach(function(name){
                    var solved={strike:'Strike',level:'Barrier Level',rebate:'Rebate'}[name]===l.solve;
                    var field={type:'dp-field',leg:l.id,field:name};
                    var props={disabled:solved,readOnly:ro,placeholder:solved?'SOLVE':'—'};
                    if(solved || (name!=='strike' && l.barrier==='None'))props.value='';
                    else if(prior[keyFor(field)]?.disabled === 'true')props.value=l[name]??'';
                    set(field,props);
                    set({type:'dp-number-wrap',leg:l.id,field:name},{className:'dp-field '+(solved?'dp-solve-field':'')});
                });
            });
            reveal('dp-structure-target',!!selected);
            syncValue({type:'dp-field',leg:'general',field:'premium'},d.premium==null?'':d.premium,{disabled:ro||!!d.zero,readOnly:ro});
            syncValue({type:'dp-field',leg:'general',field:'side'},d.side||'',{disabled:ro});
            var zeroIndex=(zeroIds||[]).findIndex(x=>x.leg==='general');
            if(zeroIndex>=0)set({type:'dp-zero',leg:'general'},{disabled:ro,checked:!!d.zero});
            return propsChanged ? {layoutKey:layoutKey,props:next} : dc.no_update;
        },
        rfqText:function(data){
            var execution=data.executionTerms;
            function price(value, unit){
                if(execution && unit==='Nominal')return value==null?'—':String(value);
                return format(value,unit);
            }
            var lines=['RFQ ID: '+data.id,
                (data.underlying||'—')+' | '+data.strategy,
                'Reference: '+price(data.reference,'Nominal'),
                'Size: '+(execution?data.size+' base options':smallNumber(data.size)+' '+data.size_unit)];
            if(data.underlying_enabled!==false){
                lines.push('Underlying position: '+({BUY:'Client Buys Underlying',SELL:'Client Sells Underlying',OWN:'Client Currently Owns Underlying'}[data.underlying_position]||'Not selected'),
                    'Borrow: '+(data.borrow==='Subsidized'?format(data.rate,'Percentage')+' p.a.':data.borrow));
            }
            lines.push('Quote unit: '+data.unit);
            var active=solveLegs(data),solve=active[0],shared=active.length>1,unknown=shared?'SOLVE X':'SOLVE';
            var mixed=new Set(active.map(l=>l.solve)).size>1;
            (data.legs||[]).forEach(function(l,i){
                lines.push('', 'Leg '+(i+1)+': '+l.direction+' '+l.option+
                    ' | Exercise: '+(l.exercise_style||'European')+
                    ' | Strike: '+(l.solve==='Strike'?unknown:price(l.strike,data.unit))+
                    ' | Expiry: '+(l.maturity||'—')+' | Ratio: '+format(l.ratio,'Percentage'));
                if(l.barrier!=='None'){
                    lines.push('Barrier: '+l.barrier+' '+(l.solve==='Barrier Level'?unknown:price(l.level,data.unit))+' | Direction: '+(barrierDirection(data.unit,execution?Number(data.reference):data.reference,execution&&l.level!=null?Number(l.level):l.level)||(l.solve==='Barrier Level'?'SOLVE':'Pending level / reference'))+' | Observation: '+l.observation);
                    if(l.rebate!=null||l.solve==='Rebate')lines.push('Rebate: '+(l.solve==='Rebate'?unknown:price(l.rebate,data.unit)));
                }
            });
            if(mixed){
                const members=data.legs.flatMap((l,i)=>l.solve!=='None' ? ['Leg '+(i+1)+' '+l.solve] : []);
                lines.push('', 'Shared Solve X: '+members.join(', '));
            }else if(shared){
                lines.push('', 'Shared '+solve.solve+' Solve X: Legs '+data.legs.map((l,i)=>l.solve!=='None'?i+1:null).filter(Boolean).join(', '));
            }
            if(solve)lines.push('', 'Target Structure Premium: '+(data.zero?'Zero Cost':format(data.premium,data.unit))+(data.zero?'':' · '+(data.side||'Side not selected')));
            if(execution){
                lines.push('', 'Account: '+execution.allocation, 'Executed delta: '+execution.executed);
                if(execution.shared)lines.push(execution.shared);
                if(execution.cross!=null)lines.push('Client premium: '+price(execution.cross,'Nominal')+(execution.crossSide?' '+execution.crossSide:''));
                return lines.join('\n');
            }
            lines.push('', 'Please quote '+(data.side||'Bid/Ask')+' '+(mixed?'shared value X':shared?'shared '+solve.solve+' X':solve?solve.option+' '+solve.solve:'Structure Premium')+' ('+data.unit+') + optional Delta.');
            return lines.join('\n');
        },
        copy:async function(text){
            var ok=false;
            try {if(navigator.clipboard && window.isSecureContext){await navigator.clipboard.writeText(text);ok=true;}}catch(e){}
            if(!ok){var el=document.createElement("textarea");el.value=text;el.style.position="fixed";el.style.left="-9999px";
                var active=document.activeElement;document.body.appendChild(el);el.select();
                try{ok=document.execCommand("copy");}catch(e){}el.remove();if(active)active.focus();}
            if(!ok)window.prompt("Copy RFQ",text);
            return {copied:ok,at:Date.now()};
        },
        copySharedRfq:async function(clicks, context, text){
            if(dc.callback_context.triggered_id !== "dp-share-copy" || !clicks || !context || !text) return "";
            const result = await dc.derivativeRfq.copy(text);
            return result.copied ? "✓ RFQ text copied" : "Select the RFQ text to copy it manually.";
        },
        trackSharedRfqSelections:function(selected, context, previous){
            if (!context?.editable) return null;
            const current = selected || [];
            const sameDialog = previous?.opened_at === context.opened_at;
            const last = new Set(sameDialog ? previous.selected : context.initial);
            const next = new Set(current);
            const times = new Map(sameDialog ? Object.entries(previous.times) : []);
            const timestamp = new Date().toISOString();
            for (const maker of last) if (!next.has(maker)) times.delete(maker);
            for (const maker of next) if (!last.has(maker)) times.set(maker, timestamp);
            return {opened_at: context.opened_at, selected: current, times: Object.fromEntries(times)};
        },
        copyGrid:function(n,rows,cols){
            if(!n)return dc.no_update;
            var fields=[];
            function flatten(list,prefix){(list||[]).forEach(col=>{if(col.children)flatten(col.children,(col.headerName||"")+" ");
                else if(col.field && col.colId!=="derivatives_actions" && col.field!=="view")fields.push({field:col.field,label:(prefix||"")+col.headerName});});}
            flatten(cols,"");
            var lines=[fields.map(c=>c.label).join("\t")];
            (rows||[]).forEach(row=>lines.push(fields.map(c=>{var q=row[c.field];
                if(q?.status==='PASS')return 'Pass';
                if(q?.legacy_text)return q.legacy_text.replace(/[\t\r\n]/g,' ');
                if(q?.received_rfq !== undefined && q.value == null)return '';
                if(q && typeof q==="object")return format(q.value,q.unit)+(q.side?' '+q.side:'')+(q.unit==='Nominal'?' nominal':'')+(q.delta!=null?" Δ "+formatDelta(q.delta,q.delta_unit):"")+(q.best?' [best]':'');
                if(c.field==='underlying')return row.underlying+' · Ref. '+format(row.reference,'Nominal');
                if(c.field==='strategy')return row.strategy+' · '+row.structure_text;
                if(c.field==='size_value')return smallNumber(row.size_value)+' '+row.size_unit_label;
                if(c.field==='expiry')return row.maturities_text+' · '+row.borrow_label;
                if(c.field==='quote_label')return row.quote_label+' · '+row.target_label;
                return String(q==null?"":q).replace(/[\t\r\n]/g," ");}).join("\t")));
            return dc.derivativeRfq.copy(lines.join("\n"));
        }
    };
})();
