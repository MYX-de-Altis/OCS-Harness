import java.io.*;
import java.awt.Point;
import java.util.*;
import java.nio.file.*;
import java.lang.reflect.*;
import javax.swing.KeyStroke;
import java.nio.charset.StandardCharsets;

// Compile with the system JDK 8, then run with the Java bundled with VASSAL.
public class NativeTurn extends VerifyGame {
    Object module, gs, tracker;
    int emptyStacks=0;
    PrintWriter out;
    Map<String,Object> aliases = new HashMap<>();
    Map<String,Object> maps = new HashMap<>();
    Map<String,Point> snapped = new HashMap<>();
    static void check(boolean ok, String why) {
        if (!ok) throw new IllegalArgumentException(why);
    }
    static String enc(String s) {
        return Base64.getEncoder().encodeToString(s.getBytes(StandardCharsets.UTF_8));
    }
    void report(String kind, String... values) {
        out.print(kind);
        for (String v:values) out.print("\t"+enc(v));
        out.println();
        out.flush();
    }
    Collection<?> components(String name) throws Exception {
        return (Collection<?>)call(module,"getAllDescendantComponentsOf",cls(name));
    }
    Object piece(String id) throws Exception {
        Object p=aliases.containsKey(id)?aliases.get(id):call(gs,"getPieceForId",id);
        check(p!=null && call(p,"getMap")!=null && !cls("counters.Stack").isInstance(p),"unknown counter "+id);
        return p;
    }
    void record(Object cmd) throws Exception {
        check(cmd!=null,"action returned no command");
        String s=(String)call(module,"encode",cmd);
        check(s!=null && !s.isEmpty() && !s.equals("null"),"empty native command");
        report("COMMAND",s);
    }
    String trackerState() throws Exception {
        return tracker==null?"":(String)call(tracker,"getState");
    }
    final Map<Object,Map<String,Point>> places=new HashMap<>();
    // 格号或区域名 -> 坐标。不靠任何游戏的坐标公式：在图板上按网点取样，问模组自己每一点叫什么。
    Point locate(Object map, String name) throws Exception {
        Map<String,Point> known=places.get(map);
        if(known==null) { known=new HashMap<>(); places.put(map,known); sample(map,40,known,null); }
        Point pt=known.get(name);
        if(pt==null) pt=sample(map,10,known,name);
        if(pt==null) {
            // 报错时给出几个相近的名称，方便改正写法
            String key=name.replaceAll("[^0-9]","");
            List<String> near=new ArrayList<>();
            for(String k:known.keySet()) if(near.size()<8 && !key.isEmpty() && k.replaceAll("[^0-9]","").equals(key)) near.add(k);
            for(String k:known.keySet()) if(near.size()<8) near.add(k);
            throw new IllegalArgumentException("no such location on "+call(map,"getMapName")+": "+name+"; "+known.size()+" known, e.g. "+near);
        }
        Point snapped=(Point)call(map,"snapTo",pt);
        return name.equals(call(map,"locationName",snapped))?snapped:pt;
    }
    Point sample(Object map, int step, Map<String,Point> known, String want) throws Exception {
        for(Object b:(Collection<?>)call(map,"getBoards")) {
            java.awt.Rectangle r=(java.awt.Rectangle)call(b,"bounds");
            for(int y=r.y+step/2;y<r.y+r.height;y+=step)
                for(int x=r.x+step/2;x<r.x+r.width;x+=step) {
                    Point pt=new Point(x,y);
                    String name=(String)call(map,"locationName",pt);
                    if(name==null || name.isEmpty()) continue;
                    if(!known.containsKey(name)) known.put(name,pt);
                    if(name.equals(want)) return pt;
                }
        }
        return null;
    }
    void move(Object p, Object map, Point pt, boolean snap) throws Exception {
        check(map!=null,"unknown map");
        String key=call(map,"getMapName")+" "+pt;
        if (snap) {
            pt=(Point)call(map,"snapTo",pt);
            snapped.put(key,new Point(pt));
        } else if(snapped.containsKey(key)) {
            // A preceding move created this stack. Its native center may
            // differ from the printed-grid estimate by a few pixels.
            pt=new Point(snapped.get(key));
        }
        check(call(map,"findBoard",pt)!=null,"destination outside board "+pt);
        record(call(map,"placeOrMerge",p,pt));
        check(call(p,"getMap")==map && pt.equals(call(p,"getPosition")),"move failed");
        report("POSITION",call(p,"getId").toString(),call(map,"getMapName").toString(),""+pt.x,""+pt.y);
    }
    void menu(Object p,String name) throws Exception {
        String key=(String)cls("counters.Properties").getField("KEY_COMMANDS").get(null);
        Object[] all=(Object[])call(p,"getProperty",key);
        KeyStroke stroke=null;
        for(Object kc:all) {
            String label=(String)call(kc,"getName");
            if(label==null || !(Boolean)call(kc,"isEnabled")) continue;
            KeyStroke k=(KeyStroke)call(kc,"getKeyStroke");
            if(k==null) continue;
            if(name.isEmpty()) report("MENU",call(p,"getId").toString(),label,k.toString());
            if(name.equals(label)){
                check(stroke==null || stroke.equals(k),"ambiguous command "+name);
                stroke=k;
            }
        }
        if(name.isEmpty()) return;
        check(stroke!=null,"command unavailable "+name);
        Set<Object> before=Collections.newSetFromMap(new IdentityHashMap<Object,Boolean>());
        before.addAll((Collection<?>)call(gs,"getAllPieces"));
        record(call(p,"keyEvent",stroke));
        // PlaceMarker assigns ParentID after it has captured AddPiece.
        // Preserve that link in the replay as a separate reversible change.
        for(Object child:(Collection<?>)call(gs,"getAllPieces")){
            if(before.contains(child) || cls("counters.Stack").isInstance(child)) continue;
            Object parent=call(child,"getProperty","ParentID");
            if(parent==null || parent.toString().isEmpty()) continue;
            Method set=cls("property.PersistentPropertyContainer").getMethod("setPersistentProperty",Object.class,Object.class);
            String current=(String)call(child,"getState");
            set.invoke(child,"ParentID",null);
            check(!current.equals(call(child,"getState")),"missing serialized parent link");
            Object link=cls("command.ChangeTracker").getConstructor(cls("counters.GamePiece")).newInstance(child);
            set.invoke(child,"ParentID",parent);
            check(current.equals(call(child,"getState")),"parent link restore failed");
            record(call(link,"getChangeCommand"));
        }
    }
    void apply(String[] a) throws Exception {
        String op=a[0];
        if(op.equals("weatherDie")) {
            // Same RNG and 1..6 conversion as VASSAL's DiceButton. A partial
            // journal must be inspected, never replaced with another draw.
            Path target=Paths.get(System.getProperty("ocs.weatherJournal"));
            try(java.nio.channels.FileChannel file=java.nio.channels.FileChannel.open(
                    target, StandardOpenOption.CREATE_NEW, StandardOpenOption.WRITE)) {
                int count=Integer.parseInt(a[1]);
                check(count>=1 && count<=20,"invalid weather dice count");
                Random rng=(Random)call(module,"getRNG");
                StringBuilder result=new StringBuilder();
                for(int i=0;i<count;i++) result.append(rng.nextInt(6)+1);
                java.nio.ByteBuffer bytes=java.nio.ByteBuffer.wrap(result.toString().getBytes(StandardCharsets.US_ASCII));
                while(bytes.hasRemaining()) file.write(bytes);
                file.force(true);
                report("WEATHER_DIE",result.toString());
            }
            return;
        }
        if(op.equals("maps")) {
            // 列出各图板：名称、整幅尺寸（图板坐标）、当前盘面上的算子数。出图前用来选图板。
            for(Map.Entry<String,Object> e:maps.entrySet()) {
                java.awt.Dimension d=(java.awt.Dimension)call(e.getValue(),"mapSize");
                report("MAP",e.getKey(),""+d.width,""+d.height,""+((Object[])call(e.getValue(),"getPieces")).length);
            }
            return;
        }
        if(op.equals("image")) {
            // 把一张图板按当前盘面画成 PNG：图板、格网和算子都由 VASSAL 自己画，不经屏幕。
            // a[1] 图板名，a[2] 输出文件，a[3] 长边上限（像素），a[4] 区域 "x,y,w,h"（图板坐标，空 = 整幅）。
            Object pick=maps.get(a[1]);
            if(a[1].isEmpty()) {
                // 没指定图板：取算子最多的那张（主图板）
                int most=-1;
                for(Object m:maps.values()) {
                    int n=((Object[])call(m,"getPieces")).length;
                    if(n>most) { most=n; pick=m; }
                }
            }
            final Object map=pick;
            check(map!=null,"unknown map "+a[1]);
            String mapName=(String)call(map,"getMapName");
            int max=Integer.parseInt(a[3]);
            check(max>=64 && max<=8192,"image size limit must be 64..8192");
            java.awt.Dimension full=(java.awt.Dimension)call(map,"mapSize");
            java.awt.Rectangle r=new java.awt.Rectangle(0,0,full.width,full.height);
            if(a[4].startsWith("@")) {
                // "@格号或区域名,半径"：以模组自己认的那个位置为中心取一块
                int cut=a[4].lastIndexOf(',');
                check(cut>1,"region must be @name,radius");
                int rad=Integer.parseInt(a[4].substring(cut+1));
                check(rad>0,"radius must be positive");
                Point at=locate(map,a[4].substring(1,cut));
                r=r.intersection(new java.awt.Rectangle(at.x-rad,at.y-rad,2*rad,2*rad));
                check(!r.isEmpty(),"region outside the map "+a[4]);
            } else if(!a[4].isEmpty()) {
                String[] q=a[4].split(",");
                check(q.length==4,"region must be x,y,w,h");
                r=r.intersection(new java.awt.Rectangle(Integer.parseInt(q[0]),Integer.parseInt(q[1]),Integer.parseInt(q[2]),Integer.parseInt(q[3])));
                check(!r.isEmpty(),"region outside the map "+a[4]);
            }
            final double s=Math.min(1.0,(double)max/Math.max(r.width,r.height));
            // 让 VASSAL 直接按要的比例画（图板和算子都用它自己的缩放），画完把视图比例还原
            final Object zoomer=call(map,"getZoomer");
            final Double before=zoomer==null?null:(Double)call(zoomer,"getZoomFactor");
            final Method setZoom=zoomer==null?null:zoomer.getClass().getMethod("setZoomFactor",double.class);
            final Exception[] bad=new Exception[1];
            if(zoomer!=null) java.awt.EventQueue.invokeAndWait(()->{ try { setZoom.invoke(zoomer,s); } catch(Exception e) { bad[0]=e; } });
            if(bad[0]!=null) throw bad[0];
            double zoom=(Double)call(map,"getZoom");
            int w=Math.max(1,(int)Math.round(r.width*s)), h=Math.max(1,(int)Math.round(r.height*s));
            final java.awt.image.BufferedImage img=new java.awt.image.BufferedImage(w,h,java.awt.image.BufferedImage.TYPE_INT_RGB);
            final java.awt.Graphics2D g=img.createGraphics();
            g.setColor(java.awt.Color.WHITE); g.fillRect(0,0,w,h);
            g.setRenderingHint(java.awt.RenderingHints.KEY_INTERPOLATION,java.awt.RenderingHints.VALUE_INTERPOLATION_BILINEAR);
            g.setRenderingHint(java.awt.RenderingHints.KEY_RENDERING,java.awt.RenderingHints.VALUE_RENDER_QUALITY);
            // paintRegion 用视图坐标（图板坐标 × 当前缩放）；这里把它缩到要的大小
            final java.awt.Rectangle c=new java.awt.Rectangle((int)Math.floor(r.x*zoom),(int)Math.floor(r.y*zoom),
                (int)Math.ceil(r.width*zoom),(int)Math.ceil(r.height*zoom));
            g.scale(s/zoom,s/zoom);
            g.translate(-c.x,-c.y);
            g.setClip(c);
            // 第三个参数（观察者）给 null：图板瓦片同步载入后再画；给了视图组件的话没载完的瓦片会留白
            final Method paint=map.getClass().getMethod("paintRegion",java.awt.Graphics.class,java.awt.Rectangle.class,java.awt.Component.class);
            java.awt.EventQueue.invokeAndWait(()->{
                try { paint.invoke(map,g,c,null); } catch(Exception e) { bad[0]=e; }
                try { if(zoomer!=null) setZoom.invoke(zoomer,before); } catch(Exception e) { if(bad[0]==null) bad[0]=e; }
            });
            g.dispose();
            if(bad[0]!=null) throw bad[0];
            // 对当前进程（不持任何一方）隐藏或遮盖的算子数：非零时这张图不是全知视角
            int masked=0, shown=0;
            Class<?> props=cls("counters.Properties");
            String hid=(String)props.getField("INVISIBLE_TO_ME").get(null), obs=(String)props.getField("OBSCURED_TO_ME").get(null);
            Class<?> stack=cls("counters.Stack");
            for(Object p:(Collection<?>)call(gs,"getAllPieces")) {
                if(stack.isInstance(p) || call(p,"getMap")!=map) continue;
                if(!r.contains((Point)call(p,"getPosition"))) continue;
                shown++;
                if(Boolean.TRUE.equals(call(p,"getProperty",hid)) || Boolean.TRUE.equals(call(p,"getProperty",obs))) masked++;
            }
            File target=new File(a[2]);
            check(target.isAbsolute() && !target.exists(),"image target must be a new absolute path");
            check(javax.imageio.ImageIO.write(img,"png",target),"no PNG writer");
            report("IMAGE",mapName,target.getPath(),""+w,""+h,r.x+","+r.y+","+r.width+","+r.height,""+shown,""+masked);
            return;
        }
        if(op.equals("step")) { report("STEP",a[1]); return; }
        if(op.equals("phase")) {
            check(tracker!=null,"module has no turn tracker");
            String prev=(String)call(tracker,"getState");
            check(prev.startsWith("0|"+a[1]+";"),"unexpected tracker "+prev);
            String next="0|"+a[2]+prev.substring(prev.indexOf(';'));
            Object cmd=call(tracker,"decode","TURN"+call(tracker,"getId")+"\t"+next);
            call(cmd,"execute"); record(cmd);
            check(next.equals(call(tracker,"getState")),"tracker update failed");
            report("PHASE",a[2]); return;
        }
        if(op.equals("global")) {
            Object found=null;
            for(Object c:components("build.module.GlobalKeyCommand")){
                if(a[1].equals(call(c,"getConfigureName"))) {
                    check(found==null,"ambiguous global"); found=c;
                }
            }
            check(found!=null,"unknown global "+a[1]);
            call(module,"pauseLogging");
            call(found,"apply");
            Object cmd=call(module,"resumeLogging");
            if(cmd!=null) {
                String raw=(String)call(module,"encode",cmd);
                if(raw!=null && !raw.replace("\\","").replace("\u001b","").trim().isEmpty())
                    report("COMMAND",raw);
            }
            report("GLOBAL",a[1]);
            return;
        }
        if(op.equals("placeat")) {
            // 按模组自己的格网把格号或区域名换成坐标，再放一枚算子。用于按剧本书生成初设。
            Object slot=null;
            for(Object v:components("build.widget.PieceSlot"))
                if(a[2].equals(call(v,"getGpId"))) {slot=v;break;}
            check(slot!=null,"unknown piece slot "+a[2]);
            Object map=maps.get(a[3]);
            check(map!=null,"unknown map "+a[3]);
            Point pt=locate(map,a[4]);
            Object p=call(call(cls("counters.PieceCloner"),"getInstance"),"clonePiece",call(slot,"getPiece"));
            record(call(map,"placeOrMerge",p,pt));
            check(call(p,"getMap")==map,"placement failed");
            Point at=(Point)call(p,"getPosition");
            check(a[4].equals(call(map,"locationName",at)),"piece landed in "+call(map,"locationName",at)+" not "+a[4]);
            aliases.put(a[1],p);
            report("ALIAS",a[1],call(p,"getId").toString());
            report("POSITION",call(p,"getId").toString(),a[3],""+at.x,""+at.y);
            return;
        }
        if(op.equals("place")) {
            Object slot=null;
            for(Object v:components("build.widget.PieceSlot"))
                if(a[2].equals(call(v,"getGpId"))) {slot=v;break;}
            check(slot!=null,"unknown marker "+a[2]);
            Object p=call(call(cls("counters.PieceCloner"),"getInstance"),"clonePiece",call(slot,"getPiece"));
            move(p,maps.get(a[3]),new Point(Integer.parseInt(a[4]),Integer.parseInt(a[5])),Boolean.parseBoolean(a[6]));
            aliases.put(a[1],p);
            report("ALIAS",a[1],call(p,"getId").toString());
            return;
        }
        if(op.equals("clone")) {
            // 复制盘面上的一枚算子，放在原处。步骤照 VASSAL 自己的 Clone 特性：经 AddPiece 编码再解码得到副本，
            // 清掉编号后登记进对局（得到新编号），再放回原位置。拆分运输算子时用。
            Object src=piece(a[2]);
            Class<?> gp=cls("counters.GamePiece");
            Constructor<?> add=cls("command.AddPiece").getConstructor(gp);
            Object copy=call(call(module,"decode",call(module,"encode",add.newInstance(src))),"getTarget");
            gp.getMethod("setId",String.class).invoke(copy,(Object)null);
            call(gs,"addPiece",copy);
            call(copy,"setState",call(src,"getState"));   // 副本刚建出来是初始状态，这一步才带上原算子的状态
            String id=(String)call(copy,"getId");
            check(id!=null && !id.equals(call(src,"getId")),"clone got no id of its own");
            record(add.newInstance(copy));
            Object map=call(src,"getMap");
            Point pt=(Point)call(src,"getPosition");
            record(call(map,"placeOrMerge",copy,pt));
            check(call(copy,"getMap")==map && pt.equals(call(copy,"getPosition")),"clone placement failed");
            check(call(src,"getState").equals(call(copy,"getState")),"clone state differs");
            aliases.put(a[1],copy);
            report("ALIAS",a[1],id);
            report("POSITION",id,call(map,"getMapName").toString(),""+pt.x,""+pt.y);
            return;
        }
        Object p=piece(a[1]);
        if(op.equals("menu")) menu(p,a[2]);
        else if(op.equals("move")) move(p,maps.get(a[2]),new Point(Integer.parseInt(a[3]),Integer.parseInt(a[4])),Boolean.parseBoolean(a[5]));
        else if(op.equals("remove")) {
            Object cmd=cls("command.RemovePiece").getConstructor(cls("counters.GamePiece")).newInstance(p);
            call(cmd,"execute");record(cmd);
            check(call(gs,"getPieceForId",a[1])==null,"removal failed");
        }
        else if(op.equals("set")) {
            String[] fields=((String)call(p,"getState")).split("\t",-1);
            int ix=fields.length+Integer.parseInt(a[2]);
            check(ix>=0 && ix<fields.length-1 && fields[ix].replace("\\","").equals(a[3]),"unexpected field "+a[1]+" "+a[2]+" "+fields[ix]);
            Object change=cls("command.ChangeTracker").getConstructor(cls("counters.GamePiece")).newInstance(p);
            fields[ix]=a[4]+fields[ix].substring(a[3].length());
            call(p,"setState",String.join("\t",fields));
            record(call(change,"getChangeCommand"));
            check(((String)call(p,"getState")).split("\t",-1)[ix].equals(fields[ix]),"state rejected");
        }
        else throw new IllegalArgumentException(op);
    }
    // VASSAL 默认装的是占位配置 DummyConfig，自报版本 1.2.3，载入任何模组都会弹 Version Mismatch。
    // 正式客户端在启动时换成 StandardConfig，这里也照做。配置目录由 APPDATA / user.home 决定，
    // 调用方把两者都指到临时目录，不碰玩家自己的 VASSAL 设置。
    static String engineVersion() throws Exception {
        Class<?> info=cls("Info");
        try {
            Class<?> config=cls("launch.Config");
            info.getMethod("setConfig",config).invoke(null,cls("launch.StandardConfig").getConstructor().newInstance());
        } catch (ClassNotFoundException | NoSuchMethodException old) { /* 旧版引擎没有可换的配置 */ }
        String v=(String)info.getMethod("getVersion").invoke(null);
        check(!"1.2.3".equals(v),"VASSAL is still running on its placeholder config");
        return v;
    }
    // 记下 VASSAL 打开过的每个窗口。进程卡在对话框上时，调用方据此报出是哪一个。
    static void watchWindows() {
        java.awt.Toolkit.getDefaultToolkit().addAWTEventListener(e -> {
            if(e.getID()!=java.awt.event.WindowEvent.WINDOW_OPENED) return;
            java.awt.Window win=((java.awt.event.WindowEvent)e).getWindow();
            String title=win instanceof java.awt.Dialog?((java.awt.Dialog)win).getTitle():win instanceof java.awt.Frame?((java.awt.Frame)win).getTitle():"";
            boolean modal=win instanceof java.awt.Dialog&&((java.awt.Dialog)win).isModal();
            StringBuilder text=new StringBuilder();
            texts(win,text);
            // 只在调用方明确要求时（生成初设）关掉等人点击的对话框，等同于点“取消”。正式执行不这样做。
            boolean dismiss=modal && System.getProperty("ocs.dismiss")!=null;
            try(Writer w=new OutputStreamWriter(new FileOutputStream("windows",true),StandardCharsets.UTF_8)){
                w.write(win.getClass().getName()+(modal?" modal":"")+(dismiss?" dismissed":"")+" ["+title+"] "+text+"\n");
            } catch(IOException ignored) {}
            if(dismiss) javax.swing.SwingUtilities.invokeLater(win::dispose);
        }, java.awt.AWTEvent.WINDOW_EVENT_MASK);
    }
    static void texts(java.awt.Component c, StringBuilder out) {
        if(out.length()>400) return;
        String s=null;
        if(c instanceof javax.swing.JLabel) s=((javax.swing.JLabel)c).getText();
        else if(c instanceof javax.swing.AbstractButton) s=((javax.swing.AbstractButton)c).getText();
        else if(c instanceof javax.swing.text.JTextComponent) s=((javax.swing.text.JTextComponent)c).getText();
        if(s!=null && !s.trim().isEmpty()) out.append(s.replaceAll("\\s+"," ").trim()).append(" | ");
        if(c instanceof java.awt.Container) for(java.awt.Component k:((java.awt.Container)c).getComponents()) texts(k,out);
    }
    void start(String[] args) throws Exception {
        watchWindows();
        String version=engineVersion();
        if(args.length==1 && args[0].equals("--version")) {
            try(PrintWriter w=new PrintWriter("version","UTF-8")){w.print(version);}
            return;
        }
        check(!(Boolean)cls("Info").getMethod("isModuleTooNew",String.class).invoke(null,System.getProperty("ocs.module.vassal","0")),
              "module needs a newer VASSAL than "+version);
        Constructor<?> c=cls("launch.Player$PlayerMenuManager").getDeclaredConstructor();
        c.setAccessible(true);c.newInstance();
        Object archive=cls("tools.DataArchive").getConstructor(String.class).newInstance(args[0]);
        module=cls("launch.BasicModule").getConstructor(archive.getClass()).newInstance(archive);
        call(cls("build.GameModule"),"init",module);
        gs=call(module,"getGameState");
        call(call(gs,"decodeSavedGame",new File(args[1])),"execute");
        java.awt.EventQueue.invokeAndWait(()->{});
        Iterator<?> trackers=components("build.module.turn.TurnTracker").iterator();
        tracker=trackers.hasNext()?trackers.next():null;   // 多数模组没有回合轨
        for(Object map:(Collection<?>)call(cls("build.module.Map"),"getMapList"))
            maps.put((String)call(map,"getMapName"),map);
        out=new PrintWriter("response","UTF-8");
        if(args.length==2) {
            Object logger=call(module,"getLogger");
            Field f=logger.getClass().getDeclaredField("logInput"); f.setAccessible(true);
            int n=0;
            if((Boolean)call(logger,"hasMoreCommands")){
                for(Object cmd:(List<?>)f.get(logger)){
                    call(cmd,"execute");
                    java.awt.EventQueue.invokeAndWait(()->{});
                    report("REPLAY",""+(++n),trackerState());
                }
            }
            PrintWriter wr=new PrintWriter("states","UTF-8");
            Class<?> stack=cls("counters.Stack");
            for(Object p:(Collection<?>)call(gs,"getAllPieces")){
                // 空堆叠不承载任何对局状态。3.8 起存档不再保留它，回放后却还留着，比对时不计。
                if(stack.isInstance(p) && (Integer)call(p,"getPieceCount")==0) { emptyStacks++; continue; }
                Object parent=call(p,"getParent");
                wr.println(call(p,"getId")+" "+(parent==null?"root":call(parent,"getId"))+" "+call(p,"getPosition")+" "+enc((String)call(p,"getState")));
            }
            wr.close();
        } else {
            check(!(Boolean)call(call(module,"getLogger"),"hasMoreCommands"),"expected VSAV");
            for(String line:Files.readAllLines(Paths.get(args[2]),StandardCharsets.UTF_8)){
                String[] a=line.split("\t",-1);
                try {apply(a);} catch(Exception e){throw new Exception("failed: "+line,e);}
            }
            if(args.length>3) {
                String save=(String)call(module,"encode",call(gs,"getRestoreCommand"));
                Files.write(Paths.get("end.txt"),save.getBytes(StandardCharsets.UTF_8));
            }
        }
        report("TRACKER",trackerState());
        out.close();
    }
    public static void main(String[] args) {
        try {new NativeTurn().start(args);System.exit(0);}
        catch(Throwable e){e.printStackTrace();System.exit(1);}
    }
}
