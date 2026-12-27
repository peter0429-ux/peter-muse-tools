#define _GNU_SOURCE
#include <dlfcn.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <arpa/inet.h>
#include <string.h>
#include <stdio.h>
#include <stdlib.h>
static int (*real_connect)(int,const struct sockaddr*,socklen_t);
int connect(int fd,const struct sockaddr*addr,socklen_t len){
 if(!real_connect) real_connect=dlsym(RTLD_NEXT,"connect");
 if(addr && addr->sa_family==AF_INET){
   struct sockaddr_in a; memcpy(&a,addr,sizeof(a));
   int port=ntohs(a.sin_port);
   const char* lp=getenv("BAMBU_MQTT_LOCAL_PORT");
   uint32_t ip=ntohl(a.sin_addr.s_addr);
   if((port==8883||port==990) && (ip>>17)==(0xc6120000>>17)){ /* only egress fake-DNS 198.18/15 */
     fprintf(stderr,"[redirect] port %d -> 127.0.0.1:%s\n",port,lp?lp:"18883");
     a.sin_addr.s_addr=htonl(0x7f000001);
     a.sin_port=htons(lp?atoi(lp)+(port==990?1:0):(port==990?18884:18883));
     return real_connect(fd,(struct sockaddr*)&a,sizeof(a));
   }
 }
 return real_connect(fd,addr,len);
}
#include <netdb.h>
static int (*real_gai)(const char*,const char*,const struct addrinfo*,struct addrinfo**);
int getaddrinfo(const char*node,const char*svc,const struct addrinfo*hints,struct addrinfo**res){
 if(!real_gai) real_gai=dlsym(RTLD_NEXT,"getaddrinfo");
 int r=real_gai(node,svc,hints,res);
 fprintf(stderr,"[dns] %s:%s -> %d\n",node?node:"(null)",svc?svc:"",r);
 return r;
}
